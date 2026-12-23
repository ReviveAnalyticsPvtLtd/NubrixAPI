"""Idempotent cross-system cleanup for administrator user-erasure requests."""

from __future__ import annotations

import math
import os
import time
import uuid

from api.commons import client as supabaseClient
from api.services.importJobs import ImportJobs
from api.services.scanBatchStore import BUCKET as SCAN_BUCKET
from api.services.support.supportFiles import BUCKET as SUPPORT_BUCKET
from api.services.adminAuditService import (
    ADMIN_AUDIT_SYSTEM_ACTOR,
    getAdminAuditService,
)
from api.services.userErasureRepository import (
    ERASURE_STEP_NAMES,
    getUserErasureRepository,
)
from api.services.userErasureRetention import ErasureLeaseLost
from utils.initMethods import invalidate_data_cache
from utils.logger import logger


_ERROR_CODES = {
    "revoke_access": "ACCESS_REVOCATION_FAILED",
    "inventory": "INVENTORY_FAILED",
    "stop_billing": "BILLING_FREEZE_FAILED",
    "delete_storage": "STORAGE_DELETE_FAILED",
    "delete_transient_state": "TRANSIENT_DELETE_FAILED",
    "delete_auth_identity": "AUTH_DELETE_FAILED",
    "delete_database_data": "DATABASE_DELETE_FAILED",
    "verify_and_finalize": "ERASURE_VERIFICATION_FAILED",
}


class UserErasureExternalCleanup:
    """Supabase Auth/Storage and Redis operations kept outside DB transactions."""

    def __init__(
        self,
        client=None,
        redisClient=None,
        cacheInvalidator=None,
        razorpayClient=None,
        redisCleanupTimeoutSeconds: float | None = None,
        monotonic=None,
    ):
        self.client = client if client is not None else supabaseClient
        self.redis = redisClient if redisClient is not None else self._buildRedis()
        self.cacheInvalidator = cacheInvalidator or invalidate_data_cache
        self.razorpayClient = razorpayClient
        self.redisCleanupTimeoutSeconds = (
            float(redisCleanupTimeoutSeconds)
            if redisCleanupTimeoutSeconds is not None
            else float(
                os.environ.get(
                    "USER_ERASURE_REDIS_CLEANUP_TIMEOUT_SECONDS", "240"
                )
            )
        )
        leaseSeconds = float(os.environ.get("USER_ERASURE_LEASE_SECONDS", "300"))
        if (
            not math.isfinite(self.redisCleanupTimeoutSeconds)
            or self.redisCleanupTimeoutSeconds <= 0
            or not math.isfinite(leaseSeconds)
            or leaseSeconds <= 0
            or self.redisCleanupTimeoutSeconds >= leaseSeconds
        ):
            raise ValueError(
                "Redis cleanup timeout must be finite, positive, and shorter than lease"
            )
        self.monotonic = monotonic or time.monotonic

    @staticmethod
    def _buildRedis():
        import redis

        socketTimeout = float(
            os.environ.get("USER_ERASURE_REDIS_SOCKET_TIMEOUT_SECONDS", "10")
        )
        return redis.Redis(
            host=os.environ.get("REDIS_HOST", "localhost"),
            port=int(os.environ.get("REDIS_PORT", 6379)),
            password=os.environ.get("REDIS_PASSWORD"),
            decode_responses=True,
            socket_connect_timeout=socketTimeout,
            socket_timeout=socketTimeout,
            health_check_interval=30,
        )

    def revokeAccess(self, userId: str) -> None:
        self.client.table("Users").update({"isBanned": True}).eq(
            "userId", userId
        ).execute()
        self.client.table("Sessions").delete().eq("userId", userId).execute()
        try:
            self.client.auth.admin.update_user_by_id(
                userId, {"ban_duration": "876000h"}
            )
        except Exception as exc:
            if not self._isMissing(exc):
                raise

    def deleteStorage(self, userId: str, projectIds: list[str]) -> dict:
        deleted = 0
        for projectId in projectIds:
            paths = self._listPaths("AnalyticsHub", projectId)
            deleted += self._removePaths("AnalyticsHub", paths)
            if self._listPaths("AnalyticsHub", projectId):
                raise RuntimeError("project storage remains")
            # photographed register pages (Photo-to-Data)
            deleted += self._removePaths(SCAN_BUCKET, self._listScanPaths(projectId))
            if self._listScanPaths(projectId):
                raise RuntimeError("scan page storage remains")

        profilePaths = [
            path
            for path in self._listPaths("userProfileImages", "")
            if path.rsplit("/", 1)[-1].startswith(f"{userId}.")
        ]
        deleted += self._removePaths("userProfileImages", profilePaths)
        if any(
            path.rsplit("/", 1)[-1].startswith(f"{userId}.")
            for path in self._listPaths("userProfileImages", "")
        ):
            raise RuntimeError("profile storage remains")
        return {"objectsDeleted": deleted}

    def deleteSupportFiles(self, userId: str, support: dict) -> dict:
        """The user's screenshots, everything stored under their address, and the other files on their tickets."""
        folders = [f"user/{userId}", *(f"email/{emailHash}" for emailHash in support["emailHashes"])]

        def stored():
            return [path for folder in folders for path in self._listOptionalPaths(SUPPORT_BUCKET, folder)]

        paths = sorted({*stored(), *support["files"]})
        deleted = self._removePaths(SUPPORT_BUCKET, paths)
        if stored():
            raise RuntimeError("support storage remains")
        return {"supportObjectsDeleted": deleted}

    def stopBilling(self, billingCredentials: list[dict]) -> dict:
        if not billingCredentials:
            return {"providerTokensDeleted": 0}
        if self.razorpayClient is None:
            import razorpay

            self.razorpayClient = razorpay.Client(
                auth=(
                    os.environ.get("RAZORPAY_KEY_ID", ""),
                    os.environ.get("RAZORPAY_KEY_SECRET", ""),
                )
            )
        deleted = 0
        for credential in billingCredentials:
            customerId = credential.get("customerId")
            tokenId = credential.get("tokenId")
            if not customerId or not tokenId:
                continue
            try:
                self.razorpayClient.token.delete(customerId, tokenId)
                deleted += 1
            except Exception as exc:
                if not self._isMissing(exc):
                    raise
        return {"providerTokensDeleted": deleted}

    def _listPaths(self, bucketName: str, prefix: str) -> list[str]:
        bucket = self.client.storage.from_(bucketName)
        discovered: list[str] = []
        pending = [prefix]
        while pending:
            current = pending.pop()
            offset = 0
            while True:
                rows = bucket.list(
                    path=current,
                    options={"limit": 1000, "offset": offset, "sortBy": {"column": "name", "order": "asc"}},
                ) or []
                for row in rows:
                    name = row.get("name")
                    if not name:
                        continue
                    path = f"{current}/{name}" if current else name
                    if row.get("id") is None and not row.get("metadata"):
                        pending.append(path)
                    else:
                        discovered.append(path)
                if len(rows) < 1000:
                    break
                offset += len(rows)
        return discovered

    def _listScanPaths(self, projectId: str) -> list[str]:
        """A project's scan page photos."""
        return self._listOptionalPaths(SCAN_BUCKET, projectId)

    def _listOptionalPaths(self, bucketName: str, prefix: str) -> list[str]:
        """The files under a prefix; none where the bucket was never created."""
        try:
            return self._listPaths(bucketName, prefix)
        except Exception as exc:
            if "bucket not found" in str(exc).lower():
                return []
            raise

    def _removePaths(self, bucketName: str, paths: list[str]) -> int:
        bucket = self.client.storage.from_(bucketName)
        for start in range(0, len(paths), 1000):
            bucket.remove(paths[start : start + 1000])
        return len(paths)

    def deleteTransientState(self, userId: str, projectIds: list[str]) -> dict:
        deadline = self.monotonic() + self.redisCleanupTimeoutSeconds

        def ensureWithinDeadline() -> None:
            if self.monotonic() >= deadline:
                raise TimeoutError("Redis cleanup deadline exceeded")

        logger.info(
            "User erasure transient cleanup started — projects={}",
            len(projectIds),
        )
        for projectId in projectIds:
            self.cacheInvalidator(projectId)

        exactKeys = sorted({
            f"credits:v3:{userId}",
            *(f"semaphore:{projectId}" for projectId in projectIds),
            # a running import's next write is refused once its keys are gone, so it stops
            *(key for projectId in projectIds for key in ImportJobs.keys(projectId)),
        })
        prefixes = tuple(
            prefix
            for projectId in projectIds
            for prefix in (
                f"{projectId}::",
                f"transformation-preview:{projectId}:",
            )
        )

        ensureWithinDeadline()
        deleted = int(self.redis.unlink(*exactKeys) or 0)

        def scanKeys():
            cursor = 0
            while True:
                ensureWithinDeadline()
                cursor, batch = self.redis.scan(cursor=cursor, count=500)
                ensureWithinDeadline()
                for key in batch:
                    yield key
                if int(cursor) == 0:
                    return

        keys = set()
        for key in scanKeys():
            if key.startswith(prefixes):
                keys.add(key)
        ensureWithinDeadline()
        logger.info(
            "User erasure transient cleanup scan completed — keys={}",
            len(keys),
        )
        keysList = list(keys)
        for start in range(0, len(keysList), 500):
            ensureWithinDeadline()
            deleted += int(
                self.redis.unlink(*keysList[start : start + 500]) or 0
            )
        ensureWithinDeadline()
        if self.redis.exists(*exactKeys):
            raise RuntimeError("transient state remains")
        ensureWithinDeadline()
        logger.info(
            "User erasure transient cleanup completed — keys={}",
            deleted,
        )
        return {"keysDeleted": deleted}

    def deleteAuthIdentity(self, userId: str) -> None:
        try:
            self.client.auth.admin.delete_user(userId)
        except Exception as exc:
            if not self._isMissing(exc):
                raise

    def verifyExternalErasure(self, userId: str, projectIds: list[str]) -> dict:
        for projectId in projectIds:
            if self._listPaths("AnalyticsHub", projectId):
                raise RuntimeError("project storage remains")
            if self._listScanPaths(projectId):
                raise RuntimeError("scan page storage remains")
        if any(
            path.rsplit("/", 1)[-1].startswith(f"{userId}.")
            for path in self._listPaths("userProfileImages", "")
        ):
            raise RuntimeError("profile storage remains")
        try:
            result = self.client.auth.admin.get_user_by_id(userId)
            if getattr(result, "user", None) is not None:
                raise RuntimeError("auth identity remains")
        except Exception as exc:
            if not self._isMissing(exc):
                raise
        return {"externalResiduals": 0}

    @staticmethod
    def _isMissing(exc: Exception) -> bool:
        status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
        return str(status)=='404' or getattr(exc,'code',None)=='user_not_found'


class UserErasureTask:
    def __init__(
        self,
        repository=None,
        externalCleanup=None,
        auditService=None,
        enqueue=None,
        maxAttempts: int | None = None,
        leaseSeconds: int | None = None,
    ):
        self.repository = repository or getUserErasureRepository()
        self.external = externalCleanup or UserErasureExternalCleanup()
        self.audit = auditService or getAdminAuditService()
        self.enqueue = enqueue or self._enqueue
        self.maxAttempts = maxAttempts or int(
            os.environ.get("USER_ERASURE_MAX_ATTEMPTS", "5")
        )
        self.leaseSeconds = leaseSeconds or int(
            os.environ.get("USER_ERASURE_LEASE_SECONDS", "300")
        )

    @staticmethod
    def _enqueue(requestId: str) -> None:
        from nubrix.triggers.celery import runUserErasure

        runUserErasure.delay(requestId)

    def execute(self, requestId: str) -> dict:
        workerId = str(uuid.uuid4())
        request = self.repository.claimRequest(
            requestId, workerId, self.leaseSeconds
        )
        if request is None:
            return {"requestId": requestId, "status": "SKIPPED"}

        userId = request.get("target_user_id")
        if not userId:
            return {"requestId": requestId, "status": request.get("status")}

        def lease():
            if not self.repository.renewLease(requestId,workerId,self.leaseSeconds):
                raise ErasureLeaseLost('ERASURE_LEASE_LOST')

        try:
            lease()
            inventory = self.repository.inventory(userId)
        except ErasureLeaseLost:
            return {'requestId':requestId,'status':'LEASE_LOST'}
        except Exception:
            try:
                self.repository.startStep(requestId,'inventory',workerId=workerId)
                self.repository.failStep(requestId,'inventory',_ERROR_CODES['inventory'],self.maxAttempts,workerId=workerId)
            except ErasureLeaseLost:
                return {'requestId':requestId,'status':'LEASE_LOST'}
            return {'requestId':requestId,'status':'PARTIALLY_FAILED'}
        storedInventory = request.get("resource_manifest") or {}
        projectIds = sorted(set(inventory.get('projectIds',[])) | set(storedInventory.get('projectIds',[])))
        workspaceIds = sorted(set(inventory.get('workspaceIds',[])) | set(storedInventory.get('workspaceIds',[])))
        # stored too: a retry can run after the Users row, and with it the address, is gone
        support = {
            key: sorted({*inventory.get("support", {}).get(key, []), *storedInventory.get("support", {}).get(key, [])})
            for key in ("emailHashes", "files")
        }
        completed = {
            step["step_name"]
            for step in request.get("steps", [])
            if step.get("status") in {"COMPLETED", "SKIPPED", "RETAINED"}
        }

        handlers = {
            "revoke_access": lambda: self.external.revokeAccess(userId),
            "inventory": lambda: self._saveInventory(requestId,projectIds,workspaceIds,support,workerId),
            "stop_billing": lambda: self._stopBilling(
                requestId,userId,workerId
            ),
            "delete_storage": lambda: self._deleteStorage(
                userId, projectIds, support
            ),
            "delete_transient_state": lambda: self._deleteTransientState(
                userId, projectIds
            ),
            "delete_auth_identity": lambda: self.external.deleteAuthIdentity(userId),
            "delete_database_data": lambda: self._deleteDatabaseData(
                requestId, userId, projectIds, support, workerId
            ),
            "verify_and_finalize": lambda: self._verifyAndFinalize(
                requestId, userId, projectIds, support, workerId
            ),
        }

        for stepName in ERASURE_STEP_NAMES:
            if stepName in completed:
                continue
            try:
                lease()
                self.repository.startStep(requestId, stepName,workerId=workerId)
                details = handlers[stepName]() or {}
                if stepName != "verify_and_finalize":
                    lease()
                    self.repository.completeStep(requestId, stepName, details,workerId=workerId)
            except ErasureLeaseLost:
                return {'requestId':requestId,'status':'LEASE_LOST'}
            except Exception:
                errorCode = _ERROR_CODES[stepName]
                try:
                    retryScheduled = self.repository.failStep(
                        requestId, stepName, errorCode, self.maxAttempts,workerId=workerId
                    )
                except ErasureLeaseLost:
                    return {'requestId':requestId,'status':'LEASE_LOST'}
                if not retryScheduled:
                    self.audit.record(
                        action="user.erasure.failed",
                        targetType="user_erasure_request",
                        targetId=requestId,
                        changedFields=["status", "last_error_code"],
                        outcome="failed",
                        actorEmail=ADMIN_AUDIT_SYSTEM_ACTOR,
                        details={
                            "status": "PARTIALLY_FAILED",
                            "step": stepName,
                            "errorCode": errorCode,
                        },
                    )
                logger.error(
                    "User erasure step failed: request={}, step={}, code={}",
                    requestId,
                    stepName,
                    errorCode,
                )
                return {"requestId": requestId, "status": "PARTIALLY_FAILED"}

        self.audit.record(
            action="user.erasure.complete",
            targetType="user_erasure_request",
            targetId=requestId,
            changedFields=["status", "target_user_id", "reason"],
            outcome="success",
            actorEmail=ADMIN_AUDIT_SYSTEM_ACTOR,
            details={"status": "COMPLETED"},
        )
        return {"requestId": requestId, "status": "COMPLETED"}

    def _verifyAndFinalize(
        self, requestId: str, userId: str, projectIds: list[str], support: dict, workerId: str
    ) -> dict:
        self.external.deleteTransientState(userId, projectIds)
        # An import running when delete_storage ran can upload a file after it; its keys are gone now, so remove again.
        self._deleteStorage(userId, projectIds, support)
        # A support ticket being handled when the rows were deleted can be linked to the user after it.
        self.repository.deleteSupportData(userId, support["emailHashes"])
        databaseResiduals = self.repository.verifyDatabaseErasure(userId)
        if any(databaseResiduals.values()):
            raise RuntimeError("database residuals remain")
        externalResiduals = self.external.verifyExternalErasure(userId, projectIds)
        details = {"databaseResiduals": 0, **externalResiduals}
        self.repository.finalizeRequest(requestId, details,workerId=workerId)
        return details

    def _deleteStorage(self, userId: str, projectIds: list[str], support: dict) -> dict:
        details = self.external.deleteStorage(userId, projectIds) or {}
        return {**details, **(self.external.deleteSupportFiles(userId, support) or {})}

    def _deleteDatabaseData(self, requestId, userId, projectIds, support, workerId) -> None:
        self.repository.deleteSupportData(userId, support["emailHashes"])
        self.repository.deleteDatabaseData(requestId, userId, projectIds, workerId=workerId)

    def _deleteTransientState(self, userId: str, projectIds: list[str]) -> dict:
        cancelled = self.repository.cancelPendingTrialCreditSync(userId)
        details = self.external.deleteTransientState(userId, projectIds) or {}
        return {**details, "trialCreditSyncsCancelled": cancelled}

    def _saveInventory(self,requestId,projectIds,workspaceIds,support,workerId):
        self.repository.saveInventory(requestId,projectIds,workspaceIds,support=support,workerId=workerId)
        return {'projects':len(projectIds),'workspaces':len(workspaceIds)}

    def _stopBilling(self, requestId, userId, workerId) -> dict:
        self.repository.freezeBilling(userId)
        self.repository.prepareRetention(requestId,userId,workerId)
        return {'billingFrozen':True,'policyCode':'ORIGINAL_AUDITS_RETAINED'}

    def sweep(self, limit: int = 100) -> dict:
        requestIds = self.repository.listClaimable(limit)
        for requestId in requestIds:
            self.enqueue(str(requestId))
        return {"queued": len(requestIds)}


__all__ = ["UserErasureExternalCleanup", "UserErasureTask"]
