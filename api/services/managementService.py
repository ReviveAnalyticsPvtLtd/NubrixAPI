"""
managementService.py

This module provides the ManagementService class, which encapsulates business logic for project management, metadata generation, editing, deletion, and report generation for NubrixAI projects. It interacts with the Supabase client and manages project records, metadata, and reports in storage.
"""
__version__ = "1.0.0"
__author__ = "Rauhan Ahmed Siddiqui"
__all__ = ["managementService"] 


from api.services.billing.manualBillingPresentation import subscriptionDisplayFacts

from nubrix.components.metadataGenerator import MetadataGenerator
from nubrix.components.llmChainFactory import buildLlmChain
from nubrix.components.reportGenerator import ReportGenerator
from api.services.credits.creditTrackingCallback import CreditTrackingCallback
from utils.initMethods import invalidate_data_cache
from utils.llmOutputParser import parseModelJsonOutput
from api.commons import updateProjectModifiedAt
from utils.exceptionHandler import CustomException
from utils.dashboardLock import DashboardBusyError, insightsLock
from utils.storageListing import listProjectFiles, removeProjectFiles
from api.services.authenticationService import DEFAULT_PROFILE_IMAGE
from api.services.subscriptions.subscriptionFieldUtils import (
    CANONICAL_SUBSCRIPTION_SELECT,
    mapBillingModeToPlanType,
    subscriptionExperts,
    toApiPlanFields,
)
from api.services.subscriptions.paymentValidationService import (
    calculateSubscriptionDaysLeft,
    mergeSubscriptionLifecycleSnapshot,
    normalizeChurnedSubscription,
)
from concurrent.futures import ProcessPoolExecutor
from utils.projectStorage import StorageObjectNotFound, readDomainProfile, readJson, readTableBytes
from utils.sandboxSlots import isBusy
from utils.storedTables import storedTableInfo, tableReadException
from utils.logger import logger
from api.services.importJobs import importJobs
from api.commons import client
from api.models import (
    UpdateProjectState,
    CreateProject,
    EditMetadata,
    RenameProject
)
from jose import jwt
import pandas as pd
import datetime
import orjson
import json
import uuid
import os
import io

class ManagementService:
    """
    Service class for managing projects, metadata, and reports.

    Handles creation, listing, updating, and deletion of projects; generation and editing of metadata; management of bookmarks, archives, and trash; and report generation and retrieval. Interacts with the Supabase client and manages project records, metadata, and reports in storage.
    """
    def __init__(self) -> None:
        """
        Initializes the ManagementService, sets up the metadata and report generators, and the Supabase client.
        """
        logger.info("Initializing Authentication Service.")
        self.metadataGenerator = MetadataGenerator()
        self.reportGenerator = ReportGenerator()
        self.client = client

    def createProject(self, projectDetails: CreateProject, token: str) -> str:
        """
        Create a new project.
        Raises:
            CustomException:
                401 - User not authenticated
                409 - Project already exists in workspace
                422 - Invalid project details
                500 - Project creation failure
        """
        try:
            if not projectDetails.projectName or not projectDetails.workspaceId or not projectDetails.domainExpert:
                raise CustomException(
                    ValueError("Invalid project details"),
                    statusCode=422,
                    uiMessage="Invalid project details."
                )
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms=["HS256"]
            )
            existingProjects = self.client.table("Projects") \
                .select("projectName") \
                .eq("workspaceId", projectDetails.workspaceId) \
                .neq("isTrash", 1) \
                .execute().data
            if projectDetails.projectName in [x.get("projectName") for x in existingProjects]:
                raise CustomException(
                    ValueError("Duplicate project"),
                    statusCode=409,
                    uiMessage="A project with this name already exists in the workspace."
                )
            projectId = str(uuid.uuid4())
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            self.client.table("Projects").insert({
                "projectId": projectId,
                "projectName": projectDetails.projectName,
                "projectDescription": projectDetails.projectDescription,
                "ownerUserId": decodedToken["userId"],
                "ownerUserMail": decodedToken["email"],
                "workspaceId": projectDetails.workspaceId,
                "domainExpert": projectDetails.domainExpert,
                "modifiedAt": now
            }).execute()
            return projectId
        except jwt.ExpiredSignatureError:
            raise CustomException(
                ValueError("Unauthenticated"),
                statusCode=401,
                uiMessage="Please login to create a project."
            )
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(
                e,
                uiMessage="Failed to create project. Try again later."
            )
            logger.error(exception)
            raise exception
        
    def createWorkspace(self, workspaceName: str, token: str) -> str:
        """
        Create a new workspace.
        Raises:
            CustomException:
                401 - User not authenticated
                409 - Workspace already exists
                422 - Invalid workspace name
                500 - Workspace creation failure
        """
        try:
            if not workspaceName:
                raise CustomException(
                    ValueError("Invalid workspace name"),
                    statusCode=422,
                    uiMessage="Invalid workspace name."
                )
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms=["HS256"]
            )
            existingWorkspaces = self.client.table("Workspaces") \
                .select("workspaceName") \
                .eq("ownerId", decodedToken["userId"]) \
                .execute().data
            if workspaceName in [x.get("workspaceName") for x in existingWorkspaces]:
                raise CustomException(
                    ValueError("Duplicate workspace"),
                    statusCode=409,
                    uiMessage="Workspace with this name already exists."
                )
            workspaceId = str(uuid.uuid4())
            self.client.table("Workspaces").insert({
                "id": workspaceId,
                "ownerId": decodedToken["userId"],
                "ownerEmail": decodedToken["email"],
                "workspaceName": workspaceName
            }).execute()
            return workspaceId
        except jwt.ExpiredSignatureError:
            raise CustomException(
                ValueError("Unauthenticated"),
                statusCode=401,
                uiMessage="Please login to create a workspace."
            )
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(
                e,
                uiMessage="Unable to create workspace. Try again later."
            )
            logger.error(exception)
            raise exception
        
    def listProjects(self, workspaceId: str, token: str) -> pd.DataFrame:
        """
        List all projects owned by the user associated with the provided token.

        Args:
            workspaceId (str): workspaceId for which the projects needs to be listed.
            token (str): JWT token for user authentication.

        Returns:
            pd.DataFrame: DataFrame containing the user's projects.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms = ["HS256"]
            )
            data = pd.DataFrame(self.client.table("Projects").select("*").execute().data)
            if len(data) == 0:
                return data
            else:
                data = data[(data["ownerUserId"] == decodedToken["userId"]) & (data["workspaceId"] == workspaceId)]
                return data
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception
        
    def listWokspaces(self, token: str) -> pd.DataFrame:
        """
        List all workspaces owned by the user associated with the provided token.

        Args:
            token (str): JWT token for user authentication.

        Returns:
            pd.DataFrame: DataFrame containing the user's workspaces.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms = ["HS256"]
            )
            data = pd.DataFrame(self.client.table("Workspaces").select("*").execute().data)
            data = data[data["ownerId"] == decodedToken["userId"]]
            subscription = self._getCanonicalSubscription(decodedToken["userId"])
            subscribedExperts = subscriptionExperts(subscription)
            response = {
                "workspaces": data.to_dict(orient = "records"),
                "aiExperts": {
                    "subscribedExperts": subscribedExperts,
                    "allExperts": ["banking", "manufacturing", "supplychain", "telecom"]
                }
            }
            return response
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception
    
    def updateCurrentWorkspace(self, updatedWorkspaceId: str, token: str) -> None:
        """
        Update the current Workspace ID of a user.

        Args:
            updatedWorkspaceId (str): Details specifying the updated workspace id.
            token (str): Token for extracting the user id.

        Raises:
            CustomException: For any errors during update.        
        """
        try:
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms = ["HS256"]
            )
            _ = self.client.table("Users").update({"currentWorkspaceId": updatedWorkspaceId}).eq("userId", decodedToken["userId"]).execute()   
            return
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception
        
    def updateWorkspaceName(self, workspaceId: str, newWorkspaceName: str, token: str) -> None:
        """
        Update the name of a workspace.

        Args:
            workspaceId (str): The ID of the workspace to rename.
            newWorkspaceName (str): The new name for the workspace.
            token (str): JWT token for user authentication.

        Raises:
            CustomException:
                401 - User not authenticated
                404 - Workspace not found
                409 - Workspace with new name already exists
                422 - Invalid workspace name
                500 - Workspace update failure
        """
        try:
            if not newWorkspaceName:
                raise CustomException(
                    ValueError("Invalid workspace name"),
                    statusCode=422,
                    uiMessage="Invalid workspace name."
                )
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms=["HS256"]
            )
            existingWorkspace = self.client.table("Workspaces") \
                .select("*") \
                .eq("id", workspaceId) \
                .eq("ownerId", decodedToken["userId"]) \
                .execute().data
            if not existingWorkspace:
                raise CustomException(
                    ValueError("Workspace not found"),
                    statusCode=404,
                    uiMessage="Workspace not found."
                )
            existingWorkspaces = self.client.table("Workspaces") \
                .select("workspaceName") \
                .eq("ownerId", decodedToken["userId"]) \
                .execute().data
            if newWorkspaceName in [x.get("workspaceName") for x in existingWorkspaces]:
                raise CustomException(
                    ValueError("Duplicate workspace name"),
                    statusCode=409,
                    uiMessage="A workspace with this name already exists."
                )
            _ = self.client.table("Workspaces").update({"workspaceName": newWorkspaceName}).eq("id", workspaceId).execute()
            return
        except Exception as e:
            exception = CustomException(
                e,
                uiMessage="Failed to update workspace name. Try again later."
            )
            logger.error(exception)
            raise exception
        
    def deleteWorkspace(self, workspaceId: str, token: str) -> None:
        """
        Delete a workspace and all associated projects and files.

        Args:
            workspaceId (str): The ID of the workspace to delete.
            token (str): JWT token for user authentication.

        Raises:
            CustomException:
                401 - User not authenticated
                404 - Workspace not found
                500 - Workspace deletion failure
        """
        try:
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms=["HS256"]
            )
            existingWorkspace = self.client.table("Workspaces") \
                .select("*") \
                .eq("id", workspaceId) \
                .eq("ownerId", decodedToken["userId"]) \
                .execute().data
            if not existingWorkspace:
                raise CustomException(
                    ValueError("Workspace not found"),
                    statusCode=404,
                    uiMessage="Workspace not found."
                )
            projects = self.client.table("Projects") \
                .select("projectId") \
                .eq("workspaceId", workspaceId) \
                .execute().data
            for project in projects:
                self.deleteProject(projectId=project.get("projectId"))
            _ = self.client.table("Workspaces").delete().eq("id", workspaceId).execute()
            return
        except Exception as e:
            exception = CustomException(
                e,
                uiMessage="Failed to delete workspace. Try again later."
            )
            logger.error(exception)
            raise exception
        
    def updateBookmark(self, updateBookmarkDetails: UpdateProjectState) -> None:
        """
        Update the bookmark state of a project.

        Args:
            updateBookmarkDetails (UpdateProjectState): Details specifying the project and action (add/remove).

        Raises:
            CustomException: For any errors during update.
        """
        try:
            if updateBookmarkDetails.action == "add":
                _ = self.client.table("Projects").update({"isBookmarked": 1}).eq("projectId", updateBookmarkDetails.projectId).execute()
            else:
                _ = self.client.table("Projects").update({"isBookmarked": 0}).eq("projectId", updateBookmarkDetails.projectId).execute()   
            updateProjectModifiedAt(updateBookmarkDetails.projectId)
            return
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   

    def updateArchive(self, updateArchiveDetails: UpdateProjectState) -> None:
        """
        Update the archive state of a project.

        Args:
            updateArchiveDetails (UpdateProjectState): Details specifying the project and action (add/remove).

        Raises:
            CustomException: For any errors during update.
        """
        try:
            if updateArchiveDetails.action == "add":
                _ = self.client.table("Projects").update({"isArchived": 1}).eq("projectId", updateArchiveDetails.projectId).execute()
            else:
                _ = self.client.table("Projects").update({"isArchived": 0}).eq("projectId", updateArchiveDetails.projectId).execute()    
            updateProjectModifiedAt(updateArchiveDetails.projectId)
            return
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception  

    def updateTrash(self, updateTrashDetails: UpdateProjectState) -> None:
        """
        Update the trash state of a project.

        Args:
            updateTrashDetails (UpdateProjectState): Details specifying the project and action (add/remove).

        Raises:
            CustomException: For any errors during update.
        """
        try:
            if updateTrashDetails.action == "add":
                _ = self.client.table("Projects").update({"isTrash": 1}).eq("projectId", updateTrashDetails.projectId).execute()
            else:
                _ = self.client.table("Projects").update({"isTrash": 0}).eq("projectId", updateTrashDetails.projectId).execute()    
            updateProjectModifiedAt(updateTrashDetails.projectId)
            return
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
    def _attributeInfoFunc(self, projectId: str, dataframeName: str) -> tuple:
        """
        Generate attribute information string for a given dataframe in a project.

        Args:
            projectId (str): The project identifier.
            dataframeName (str): The dataframe/table name.

        Returns:
            tuple: (attribute info string, deterministic [num_rows, num_cols] shape, the real first row or {}).

        Raises:
            SandboxBusyError: When the table's reader could not get a run slot; that is a retry, not a failed read.
        """
        try:
            info = storedTableInfo(projectId, dataframeName, readTableBytes(projectId, dataframeName))
            num_rows, num_cols = info["rows"], info["cols"]
            attributeInfo = f'DATAFRAME NAME: {dataframeName}\n'
            for name, dataType in info["columns"]:
                attributeInfo += f'- {name} ({dataType})\n'
            attributeInfo += f'SHAPE: ({num_rows}, {num_cols})\n'
            if info["sampleFailed"]:
                attributeInfo += 'SAMPLE ROW: (failed to load)\n'
            elif info["sample"] is None:
                attributeInfo += 'SAMPLE ROW: (no rows)\n'
            else:
                attributeInfo += 'SAMPLE ROW:\n' + info["sample"] + '\n'
            return attributeInfo, [int(num_rows), int(num_cols)], info.get("sampleValues") or {}
        except Exception as e:
            if isBusy(e):
                raise
            logger.error(f"Failed to generate attribute info for {dataframeName} under project {projectId}: {e}")
            return f"DATAFRAME NAME: {dataframeName}\n(Metadata read failed)\n", None, {}

    def _parseModelJsonOutput(self, rawOutput: object, stage: str) -> dict:
        """Delegate to shared parser in utils.llmOutputParser."""
        return parseModelJsonOutput(rawOutput, stage)

    @staticmethod
    def filterActiveTables(metadata: dict) -> dict:
        """Return only table entries where isActive is not False.
        Tables missing the isActive key are treated as active (backward compat).
        """
        from utils.modelMetadata import activeTables
        return activeTables(metadata)

    def validateTableNameAvailable(self, projectId: str, tableName: str) -> None:
        """Check that a table name does not already exist in metadata.json (active or inactive).
        Raises CustomException(409) if the name is already taken, and
        CustomException(503) if metadata.json cannot be read.
        """
        try:
            files = self.client.storage.from_("AnalyticsHub").list(projectId, {"search": "metadata.json"})
            filenames = [x.get("name") for x in files]
            if "metadata.json" not in filenames:
                return
            metadata = readJson(projectId, "metadata.json")
            if tableName in metadata:
                raise CustomException(
                    ValueError(f"Table name '{tableName}' already exists in this project."),
                    statusCode=409,
                    uiMessage=f"A table named '{tableName}' already exists in this project. Please use a different name."
                )
        except CustomException:
            raise
        except Exception as e:
            # Refuse rather than skip: a table this check misses is overwritten on upload.
            exception = CustomException(e, statusCode=503, uiMessage="We could not check this table name right now. Please try again.")
            logger.error(exception)
            raise exception

    def _generateMetadata(self, projectId: str, userId: str | None = None, tableNames: list[str] | None = None) -> dict:
        """
        Generate metadata for data files in a project.

        Args:
            projectId (str): The project identifier.
            userId (str | None): The user ID for credit/observability tracking.
            tableNames (list[str] | None): When provided, generate metadata ONLY
                for these table names (without the .parquet extension). When None,
                generate metadata for ALL parquet files in the project (full scan).

        Returns:
            dict: Generated metadata dictionary (only for the requested tables).

        Raises:
            CustomException: For any errors during metadata generation.
        """
        try:
            if tableNames is not None:
                dataFiles = [f"{name}.parquet" for name in tableNames]
            else:
                dataFiles = [x.get("name") for x in listProjectFiles(self.client, projectId) if x.get("name").endswith(".parquet")]
            results = ""
            tableShapes: dict = {}
            tableSamples: dict = {}
            for fileName in dataFiles:
                dataframeName = fileName.replace(".parquet", "")
                info, shape, tableSamples[dataframeName] = self._attributeInfoFunc(projectId = projectId, dataframeName = dataframeName)
                results += info
                if shape is not None:
                    tableShapes[dataframeName] = shape
            from utils.llm import getLangfuseConfig
            metadataChain = self.metadataGenerator.getMetadataChain()
            metadataConfig = getLangfuseConfig(
                trace_name="MetadataGenerator", projectId=projectId, userId=userId,
                tags=["management", "metadataGeneration"],
            )
            if userId:
                metadataConfig.setdefault("callbacks", []).append(
                    CreditTrackingCallback(userId=userId, operationType="metadata_generation")
                )
            metadataRaw = metadataChain.invoke(
                {"metadata": results},
                config=metadataConfig or None,
            )
            metadata = self._parseModelJsonOutput(
                rawOutput=metadataRaw,
                stage="Metadata generation"
            )
            for tableName in metadata:
                metadata[tableName]["isActive"] = True
                # Deterministically override the LLM's shape so row/column
                # counts always match the actual parquet file and are never
                # missing from the emitted entry.
                if tableName in tableShapes:
                    metadata[tableName]["shape"] = tableShapes[tableName]
                # Never the model's copy of the sample row: prompts and the currency check take it as fact.
                metadata[tableName]["sample_row"] = tableSamples.get(tableName, {})
            return metadata
        except Exception as e:
            exception = tableReadException(e) or CustomException(e)
            logger.error(exception)
            raise exception

    @staticmethod
    def _basicMetadata(projectId: str, tableName: str) -> dict:
        """A table's entry read from its file alone, with empty descriptions the user can fill in."""
        info = storedTableInfo(projectId, tableName, readTableBytes(projectId, tableName))
        return {
            "description": "",
            "shape": [int(info["rows"]), int(info["cols"])],
            "columns": [{"name": name, "type": dataType, "description": ""} for name, dataType in info["columns"]],
            "sample_row": info.get("sampleValues") or {},
        }

    def generateMetadataForTables(self, projectId: str, tableNames: list[str], userId: str | None = None) -> dict:
        """
        Generate metadata ONLY for the specified tables and merge it into the
        existing metadata.json. This is the incremental metadata generation
        path used by the data-loader endpoints — it avoids regenerating
        metadata for tables that already exist.

        The tables are already stored, so one the model fails on or leaves out gets a basic entry without
        descriptions: every list reads metadata.json, and a table missing from it can't be seen.

        Args:
            projectId (str): The project identifier.
            tableNames (list[str]): Table names (without .parquet extension) to
                generate metadata for.
            userId (str | None): The user ID for credit/observability tracking.

        Returns:
            dict: The newly generated metadata entries (only the tables that
            were passed in).

        Raises:
            CustomException: For any errors during generation or persistence.
        """
        try:
            if not tableNames:
                return {}
            # Generate metadata only for the specified tables
            try:
                newMetadata = self._generateMetadata(
                    projectId=projectId, userId=userId, tableNames=tableNames
                )
            except Exception as e:
                if isBusy(e):
                    raise
                newMetadata = {}  # _generateMetadata logged why
            # Read the tables before metadata.json: a save landing in between would be overwritten with the older copy.
            basicMetadata, failure = {}, None
            for name in tableNames:
                if name not in newMetadata:
                    try:
                        basicMetadata[name] = self._basicMetadata(projectId, name)
                    except Exception as e:
                        logger.error(f"Table '{name}' in project {projectId} is stored but stays unlisted, it could not be read: {e}")
                        failure = e
            if failure and not newMetadata and not basicMetadata:
                raise failure
            # Load existing metadata.json (if it exists)
            files = self.client.storage.from_("AnalyticsHub").list(projectId, {"search": "metadata.json"})
            filenames = [x.get("name") for x in files]
            existingMetadata = {}
            if "metadata.json" in filenames:
                existingMetadata = readJson(projectId, "metadata.json")
            undescribed = [name for name in basicMetadata if name not in existingMetadata]
            if undescribed:
                logger.warning(f"Tables {undescribed} in project {projectId} are listed without descriptions: the model gave none.")
                newMetadata.update({name: basicMetadata[name] for name in undescribed})
            # Merge: new tables get isActive=True; existing tables being
            # re-generated preserve their previous isActive flag.
            for tableName in newMetadata:
                if tableName in existingMetadata:
                    isActive = existingMetadata.get(tableName, {}).get("isActive", True)
                    newMetadata[tableName]["isActive"] = isActive
                else:
                    newMetadata[tableName]["isActive"] = True
                existingMetadata[tableName] = newMetadata[tableName]
            # Persist the merged metadata.json
            with io.BytesIO() as buffer:
                buffer.write(json.dumps(existingMetadata, indent=4).encode("utf-8"))
                buffer.seek(0)
                self.client.storage.from_("AnalyticsHub").upload(
                    path = f"{projectId}/metadata.json",
                    file = buffer.getvalue(),
                    file_options = {"upsert": "true"}
                )
            updateProjectModifiedAt(projectId)
            # Return only the newly generated entries
            return {name: newMetadata[name] for name in tableNames if name in newMetadata}
        except Exception as e:
            exception = tableReadException(e) or CustomException(e)
            logger.error(exception)
            raise exception
        
    def _generateRawInsights(self, projectId: str, userId: str | None = None) -> list:
        """
        Run the LLM insight generation pipeline (domain KPI mapping + general insights)
        and return a flat list of {"query": str} dicts without id or isCharted fields.
        """
        domainExpert = self.client.table("Projects").select("domainExpert").eq("projectId", projectId).execute().data[0].get("domainExpert")
        metadata = readJson(projectId, "metadata.json")
        metadata = self.filterActiveTables(metadata)

        domainData = readDomainProfile(domainExpert)
        if domainData is not None:
            from utils.llm import getLangfuseConfig
            domainKpiMapperChain = buildLlmChain("DOMAINKPIMAPPER", "domainAwareKpiMappingAgentPrompt")
            kpiConfig = getLangfuseConfig(
                trace_name="DomainKpiMapper", projectId=projectId, userId=userId,
                tags=["management", "kpiMapping"],
            )
            if userId:
                kpiConfig.setdefault("callbacks", []).append(
                    CreditTrackingCallback(userId=userId, operationType="kpi_mapping")
                )
            domainKpiInsightsRaw = domainKpiMapperChain.invoke(
                {"domainProfile": domainData, "metadata": metadata},
                config=kpiConfig or None,
            )
            domainKpiInsights = self._parseModelJsonOutput(
                rawOutput=domainKpiInsightsRaw,
                stage="Domain KPI mapping"
            )
            overlapKpis = [str(value) for value in domainKpiInsights.values() if value is not None]
        else:
            logger.warning(f"No KPI profile for domain '{domainExpert}': insights for project {projectId} have no domain KPIs.")
            overlapKpis = list()

        from utils.llm import getLangfuseConfig
        insightGeneratorChain = buildLlmChain("INSIGHTGENERATOR", "insightGeneratorAgentPrompt")
        insightConfig = getLangfuseConfig(
            trace_name="InsightGenerator", projectId=projectId, userId=userId,
            tags=["management", "insightGeneration"],
        )
        if userId:
            insightConfig.setdefault("callbacks", []).append(
                CreditTrackingCallback(userId=userId, operationType="insight_generation")
            )
        insightsRaw = insightGeneratorChain.invoke(
            {"metadata": metadata},
            config=insightConfig or None,
        )
        insights = self._parseModelJsonOutput(
            rawOutput=insightsRaw,
            stage="Insight generation"
        )

        raw = []
        for kpi in overlapKpis:
            raw.append({"query": kpi})
        for insightKey in insights.keys():
            insightText = insights.get(insightKey)
            if insightText is not None:
                raw.append({"query": str(insightText)})
        return raw

    def generateInsightsForProject(self, projectId: str, preserveCharted: bool = False, userId: str | None = None) -> dict:
        """
        Generate insights for the project from its metadata and also determine the most important KPIs that can be derived from it.

        Args:
            projectId (str): The project identifier.
            preserveCharted (bool): When True, existing KPIs marked as charted are
                retained and only non-charted KPIs are regenerated. Defaults to False.
            userId (str | None): The user ID for credit/observability tracking.

        Returns:
            dict: A dictionary containing generated insights.
        """
        try:
            rawInsights = self._generateRawInsights(projectId, userId=userId)

            with insightsLock(projectId):
                if preserveCharted:
                    try:
                        existing = self.getInsights(projectId)
                        chartedItems = [i for i in existing.get("insights", []) if i.get("isCharted")]
                    except Exception:
                        chartedItems = []

                    chartedQueries = {item["query"] for item in chartedItems}
                    freshInsights = [i for i in rawInsights if i["query"] not in chartedQueries]

                    allInsights, counterValue = list(), 1
                    for item in chartedItems:
                        allInsights.append({"id": counterValue, "query": item["query"], "isCharted": True})
                        counterValue += 1
                    for item in freshInsights:
                        allInsights.append({"id": counterValue, "query": item["query"], "isCharted": False})
                        counterValue += 1
                else:
                    allInsights, counterValue = list(), 1
                    for item in rawInsights:
                        allInsights.append({"id": counterValue, "query": item["query"], "isCharted": False})
                        counterValue += 1

                insights = {"insights": allInsights}
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(insights, indent=4).encode("utf-8"))
                    buffer.seek(0)
                    self.client.storage.from_("AnalyticsHub").upload(path = f"{projectId}/insights.json", file = buffer.getvalue(), file_options = {"upsert": "true"})    
            updateProjectModifiedAt(projectId)
            return insights
        except DashboardBusyError:
            raise
        except Exception as e:
            logger.error(CustomException(e))
            raise CustomException(e)
        
    def getInsights(self, projectId: str) -> dict:
        """
        Retrieve insights for a project.

        Args:
            projectId (str): The project identifier.

        Returns:
            dict: Dictionary containing insights for in the project.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            jsonData = readJson(projectId, "insights.json")
            return jsonData
        except StorageObjectNotFound:
            # insights.json is written only by generateKpis, so its absence means no KPIs yet.
            return {"insights": []}
        except Exception as e:
            logger.error(CustomException(e))
            raise CustomException(e)

    def generateMetadata(self, projectId: str, userId: str | None = None) -> dict:
        """
        Regenerate metadata for a project. When metadata.json already exists, only
        tables that were added/modified after the last metadata.json update are
        regenerated (incremental). When no metadata.json exists, all tables are
        generated from scratch.

        This endpoint is kept for full project-level regeneration. For loading
        new data sources, the loader endpoints now generate metadata inline via
        generateMetadataForTables().

        Args:
            projectId (str): The project identifier.
            userId (str | None): The user ID for credit/observability tracking.

        Returns:
            dict: The full updated metadata dictionary.

        Raises:
            CustomException: For any errors during metadata generation or upload.
        """
        try:
            files = listProjectFiles(self.client, projectId)
            filenames = [x.get("name") for x in files]
            if "metadata.json" in filenames:
                jsonData = readJson(projectId, "metadata.json")
                dataFiles = list()
                metadataLastModifiedTime = None
                for file in files:
                    if file["name"] == "metadata.json":
                        metadataLastModifiedTime = self._storageTime(file["metadata"]["lastModified"])
                    elif os.path.splitext(file["name"])[-1] == ".parquet":
                        dataFiles.append(file)
                    else:
                        continue
                # Find tables added/modified after metadata.json was last updated
                if metadataLastModifiedTime is not None:
                    updatedFiles = [os.path.splitext(x.get("name"))[0] for x in dataFiles
                                    if self._storageTime(x["metadata"]["lastModified"]) > metadataLastModifiedTime]
                else:
                    updatedFiles = [os.path.splitext(x.get("name"))[0] for x in dataFiles]
                if updatedFiles:
                    # Generate metadata ONLY for changed tables (not all tables)
                    newMetadata = self._generateMetadata(projectId=projectId, userId=userId, tableNames=updatedFiles)
                    for key in updatedFiles:
                        if key in newMetadata:
                            isActive = jsonData.get(key, {}).get("isActive", True)
                            jsonData[key] = newMetadata[key]
                            jsonData[key]["isActive"] = isActive
            else:
                jsonData = self._generateMetadata(projectId=projectId, userId=userId)
            with io.BytesIO() as buffer:
                buffer.write(json.dumps(jsonData, indent=4).encode("utf-8"))
                buffer.seek(0)
                self.client.storage.from_("AnalyticsHub").upload(path = f"{projectId}/metadata.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
            updateProjectModifiedAt(projectId)
            return jsonData
        except Exception as e:
            exception = tableReadException(e) or CustomException(e)
            logger.error(exception)
            raise exception   

    @staticmethod
    def _storageTime(value: str) -> datetime.datetime:
        """Parse a storage lastModified time, which may carry real milliseconds or none."""
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        
    def getMetadata(self, projectId: str) -> dict:
        """
        Retrieve metadata for a project.

        Args:
            projectId (str): The project identifier.

        Returns:
            dict: Dictionary containing metadata for all tables in the project.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            files = self.client.storage.from_("AnalyticsHub").list(projectId, {"search": "metadata.json"})
            filenames = [x.get("name") for x in files]
            if "metadata.json" not in filenames:
                return dict()
            else:
                jsonData = readJson(projectId, "metadata.json")
                newJson = {"tables": []}
                for key in jsonData:
                    tableJson = {
                        "tableName": key,
                        "tableDesc": jsonData.get(key).get("description"),
                        "shape": jsonData.get(key).get("shape"),
                        "columns": jsonData.get(key).get("columns"),
                        "isActive": jsonData.get(key).get("isActive", True)
                    }
                    newJson.get("tables").append(tableJson)
                return newJson
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
    def editMetadata(self, modifiedMetadata: EditMetadata) -> dict:
        """
        Edit table or column metadata for a project.

        Args:
            modifiedMetadata (EditMetadata): Details specifying the project, table, and metadata changes.

        Returns:
            dict: The updated metadata dictionary.

        Raises:
            CustomException: For any errors during update.
        """
        try:
            jsonData = readJson(modifiedMetadata.projectId, "metadata.json")
            if modifiedMetadata.tableDescription and not (modifiedMetadata.columnName and modifiedMetadata.columnDescription):
                jsonData[modifiedMetadata.tableName]["description"] = modifiedMetadata.tableDescription
            elif (modifiedMetadata.columnName and modifiedMetadata.columnDescription) and not modifiedMetadata.tableDescription:
                columns = jsonData[modifiedMetadata.tableName]["columns"]
                for column in columns:
                    if column["name"] == modifiedMetadata.columnName:
                        idx = columns.index(column)
                columns[idx]["description"] = modifiedMetadata.columnDescription
                jsonData[modifiedMetadata.tableName]["columns"] = columns
            else:
                raise AttributeError("Invalid combination of parameters provided")
            with io.BytesIO() as buffer:
                buffer.write(json.dumps(jsonData, indent=4).encode("utf-8"))
                buffer.seek(0)
                self.client.storage.from_("AnalyticsHub").upload(path = f"{modifiedMetadata.projectId}/metadata.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
            updateProjectModifiedAt(modifiedMetadata.projectId)
            return jsonData
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception

    def toggleTableActive(self, projectId: str, tableName: str) -> dict:
        """
        Toggle the isActive flag for a table in metadata.json.

        Args:
            projectId (str): The project identifier.
            tableName (str): The table name (without .parquet extension).

        Returns:
            dict: The updated table entry with its new isActive state.

        Raises:
            CustomException: If metadata.json or the table is not found, or update fails.
        """
        try:
            jsonData = readJson(projectId, "metadata.json")
            if tableName not in jsonData:
                raise CustomException(
                    ValueError(f"Table '{tableName}' not found in metadata for project '{projectId}'."),
                    statusCode=404,
                    uiMessage=f"Table '{tableName}' not found in metadata."
                )
            currentActive = jsonData[tableName].get("isActive", True)
            jsonData[tableName]["isActive"] = not currentActive
            with io.BytesIO() as buffer:
                buffer.write(json.dumps(jsonData, indent=4).encode("utf-8"))
                buffer.seek(0)
                self.client.storage.from_("AnalyticsHub").upload(path = f"{projectId}/metadata.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
            updateProjectModifiedAt(projectId)
            return {"tableName": tableName, "isActive": jsonData[tableName]["isActive"]}
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception

    def deleteProject(self, projectId: str) -> None:
        """
        Delete a project and all associated files from storage.

        Args:
            projectId (str): The project identifier.

        Raises:
            CustomException: For any errors during deletion.
        """
        try:
            # first, so a running import stops at its next write instead of writing into a deleted project
            importJobs.forget(projectId)
        except Exception as e:
            logger.error(f"Import keys of project {projectId} could not be removed ({type(e).__name__}).")
        try:
            _ = self.client.table("Projects").delete().eq("projectId", projectId).execute()
            invalidate_data_cache(projectId)
            removeProjectFiles(self.client, projectId)
            self._removeProjectScans(projectId)
            return
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   

    def _removeProjectScans(self, projectId: str) -> None:
        """Photo-to-Data batches and page photos; anything this misses is removed by the 30-day maintenance."""
        try:
            from api.services.scanBatchStore import ScanBatchStore
            ScanBatchStore(self.client).removeProject(projectId)
        except Exception as e:
            logger.error(f"Scan batches of deleted project {projectId} could not be removed ({type(e).__name__}).")

    def listTriggers(self, projectId: str) -> list:
        """
        List all triggers associated with a project.

        Args:
            projectId (str): The project identifier.

        Returns:
            list: List of triggers for the project.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            searchResult = list(filter(lambda x: True if x["projectId"] == projectId else False, self.client.table("Projects").select("*").execute().data))[0]
            triggers = searchResult.get("triggers")
            if triggers:
                triggers = triggers.split(", ")
            else:
                triggers = list()
            return triggers
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
    def listTriggersUnderUserId(self, token: str) -> list:
        """
        List all triggers associated with the user identified by the provided token.

        Args:
            token (str): JWT token for user authentication.

        Returns:
            list: List of triggers for the user.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            userId = jwt.decode(token = token, key = os.environ["SECRET_KEY"], algorithms = ["HS256"]).get("userId")
            allTriggers = list()
            allProjects = self.client.table("Projects").select("*").execute().data or []
            for project in allProjects:
                if project.get("ownerUserId") != userId:
                    continue
                triggers = project.get("triggers")
                if not triggers or pd.isna(triggers):
                    continue
                allTriggers += [
                    trigger.strip()
                    for trigger in str(triggers).split(",")
                    if trigger.strip()
                ]
            return allTriggers
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
    def generateReport(self, projectId: str) -> dict:
        """
        Generate profiling reports for all tables in a project and upload them to storage.

        Args:
            projectId (str): The project identifier.

        Raises:
            CustomException: For any errors during report generation or upload.
        """
        try:
            allTables = self.reportGenerator.getAllTables(projectId = projectId)
            with ProcessPoolExecutor(max_workers = 5) as executor:
                futures = [executor.submit(self.reportGenerator.getProfilingReport, projectId, tableName) for tableName in allTables]
            results = [x.result() for x in futures]
            dct = dict(zip(allTables, results))
            with io.BytesIO() as buffer:
                output = orjson.dumps(dct)
                buffer.write(output)
                buffer.seek(0)
                _ = self.client.storage.from_("AnalyticsHub").upload(path = f"{projectId}/generatedReport.json", file = buffer.getvalue(), file_options = {"upsert": "true"})  
            updateProjectModifiedAt(projectId)
        except Exception as e:
            exception = tableReadException(e) or CustomException(e)
            logger.error(exception)
            raise exception   
        
    def getReport(self, projectId: str, tableName: str) -> str:
        """
        Retrieve the profiling report HTML content for a specific table in a project.

        Args:
            projectId (str): The project identifier.
            tableName (str): The table name.

        Returns:
            str: HTML content of the profiling report for the table.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            jsonData = readJson(projectId, "generatedReport.json")
            htmlContent = jsonData.get(tableName)
            return htmlContent
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
    def renameProject(self, renameDetails: RenameProject, token: str) -> None:
        """
        Rename an existing project.

        Args:
            renameDetails (RenameProject): Details containing the project ID and new project name.
            token (str): JWT token for user authentication.

        Raises:
            CustomException:
                401 - User not authenticated
                404 - Project not found
                409 - A project with the new name already exists in the workspace
                422 - Invalid project name
                500 - Project rename failure
        """
        try:
            if not renameDetails.newProjectName:
                raise CustomException(
                    ValueError("Invalid project name"),
                    statusCode=422,
                    uiMessage="Invalid project name."
                )
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms=["HS256"]
            )
            existingProject = self.client.table("Projects") \
                .select("*") \
                .eq("projectId", renameDetails.projectId) \
                .eq("ownerUserId", decodedToken["userId"]) \
                .execute().data
            if not existingProject:
                raise CustomException(
                    ValueError("Project not found"),
                    statusCode=404,
                    uiMessage="Project not found."
                )
            workspaceId = existingProject[0].get("workspaceId")
            existingProjects = self.client.table("Projects") \
                .select("projectName") \
                .eq("workspaceId", workspaceId) \
                .neq("isTrash", 1) \
                .execute().data
            if renameDetails.newProjectName in [x.get("projectName") for x in existingProjects]:
                raise CustomException(
                    ValueError("Duplicate project name"),
                    statusCode=409,
                    uiMessage="A project with this name already exists in the workspace."
                )
            _ = self.client.table("Projects").update({"projectName": renameDetails.newProjectName}).eq("projectId", renameDetails.projectId).execute()
            updateProjectModifiedAt(renameDetails.projectId)
            return
        except jwt.ExpiredSignatureError:
            raise CustomException(
                ValueError("Unauthenticated"),
                statusCode=401,
                uiMessage="Please login to rename the project."
            )
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(
                e,
                uiMessage="Failed to rename project. Try again later."
            )
            logger.error(exception)
            raise exception

    @staticmethod
    def _mapSubscriptionStatusForProfile(status: str | None) -> str:
        normalized = (status or "").strip().lower()
        mapping = {
            "none": "NONE",
            "trial": "TRIAL",
            "active": "ACTIVE",
            "renewal_upcoming": "ACTIVE",
            "payment_pending": "ACTIVE",
            "past_due": "EXPIRED",
            "suspended": "EXPIRED",
            "paused": "PAUSED",
            "cancelled": "CANCELLED",
            "expired": "EXPIRED",
        }
        return mapping.get(normalized, "NONE")

    @staticmethod
    def _mapBillingModeToPlanType(billingMode: str | None, status: str | None = None) -> str:
        return mapBillingModeToPlanType(billingMode, status)

    def _getCanonicalSubscription(self, userId: str) -> dict:
        from api.services.subscriptions.subscriptionCompatibility import usesUnifiedSubscription, refreshSubscriptionProjection
        if usesUnifiedSubscription():
            projected = {}
            refreshSubscriptionProjection(userId, projected)
            return projected
        subscription = self.client.table("subscriptions") \
            .select(CANONICAL_SUBSCRIPTION_SELECT) \
            .eq("user_id", userId) \
            .eq("is_canonical", True) \
            .limit(1) \
            .execute().data
        if not subscription:
            raise CustomException(
                ValueError("Missing subscription row"),
                statusCode=409,
                uiMessage="Subscription data is not available. Please contact support."
            )
        return subscription[0]

    def _refreshLifecycleSnapshot(self, userId: str, subscription: dict) -> int:
        from api.services.subscriptions.subscriptionCompatibility import usesUnifiedSubscription, refreshSubscriptionProjection
        if usesUnifiedSubscription():
            return refreshSubscriptionProjection(userId, subscription)
        if subscription.get("billing_mode") == "monthly_prepaid":
            from api.services.billing.manualBillingRepository import getManualBillingRepository
            from api.services.subscriptions.entitlementService import EntitlementUnavailableError
            try:
                getManualBillingRepository().getCoverageSnapshot(userId)
                refreshed = self._getCanonicalSubscription(userId)
                subscription.clear()
                subscription.update(refreshed)
            except Exception as exc:
                raise EntitlementUnavailableError("Paid coverage refresh unavailable") from exc
            return calculateSubscriptionDaysLeft(subscription.get("current_period_end"))
        expiryStr = subscription.get("current_period_end")
        daysLeft = calculateSubscriptionDaysLeft(expiryStr)
        currentStatus = (subscription.get("status") or "").lower()

        effectiveStatus = currentStatus
        from api.services.subscriptions.paymentValidationService import isPeriodExpired
        if isPeriodExpired(subscription) and expiryStr is not None and currentStatus in ("trial", "active"):
            effectiveStatus = "expired"

        billingState = mergeSubscriptionLifecycleSnapshot(
            subscription.get("billing_state"),
            currentPeriodEnd=expiryStr,
            status=effectiveStatus,
        )
        updatePayload = {"billing_state": billingState}
        if effectiveStatus != currentStatus:
            updatePayload["status"] = effectiveStatus
            updatePayload["plan_type"] = mapBillingModeToPlanType(
                subscription.get("billing_mode"), effectiveStatus,
            )

        try:
            self.client.table("subscriptions").update(updatePayload).eq("id", subscription["id"]).eq("is_canonical", True).execute()
            subscription["billing_state"] = billingState
            if effectiveStatus != currentStatus:
                subscription["status"] = effectiveStatus
            if effectiveStatus == "expired":
                normalizeChurnedSubscription(
                    self.client, subscription, "period_ended",
                )
        except Exception as e:
            logger.warning(f"Failed to update lifecycle snapshot for user {userId}: {e}")
        return daysLeft
	        
    def getUserProfile(self, token: str) -> dict:
        """
        Retrieve user profile details from the Users table.

        Args:
            token (str): JWT token for user authentication.

        Returns:
            dict: Dictionary containing user profile fields.

        Raises:
            CustomException:
                401 - User not authenticated
                404 - User not found
                500 - Failed to retrieve user profile
        """
        try:
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms=["HS256"]
            )
            userId = decodedToken["userId"]
            userRecord = self.client.table("Users") \
                .select(
                    "userId",
                    "fullName",
                    "email",
                    "profileImage",
                    "companyName",
                    "role",
	                    "profileBio"
                ) \
                .eq("userId", userId) \
                .execute().data
            if not userRecord:
                raise CustomException(
                    ValueError("User not found"),
                    statusCode=404,
                    uiMessage="User profile not found."
                )
            record = userRecord[0]
            try:
                from api.services.credits.creditService import creditService
                from api.services.credits.creditPresentation import buildProfileCreditView

                snapshot = creditService.getBalanceSnapshot(userId)
                creditsView = buildProfileCreditView(snapshot)
            except Exception:
                creditsView = None
            subscription = self._getCanonicalSubscription(userId)
            subscriptionDaysLeft = self._refreshLifecycleSnapshot(userId, subscription)
            planFields = toApiPlanFields(subscription)
            expiryStr = subscription.get("current_period_end")
            if expiryStr == "None":
                expiryStr = None
            currentStatus = self._mapSubscriptionStatusForProfile(subscription.get("status"))
            nextBilling = None
            if currentStatus == "ACTIVE":
                nextBilling = subscription.get("renewal_due_at") or expiryStr

            dbStatus = (subscription.get("status") or "none").lower()
            freshPlanType = self._mapBillingModeToPlanType(
                subscription.get("billing_mode"),
                subscription.get("status"),
            )
            jwtStatus = decodedToken.get("sub_status", "none")
            jwtPlanType = decodedToken.get("plan_type", "none")
            refreshedAccessToken = None
            # Compatibility refresh for clients that still consume plan claims.
            # Backend authorization does not depend on the returned replacement token.
            if jwtStatus != dbStatus or jwtPlanType != freshPlanType:
                decodedToken["sub_status"] = dbStatus
                decodedToken["plan_type"] = freshPlanType
                refreshedAccessToken = jwt.encode(
                    decodedToken, os.environ["SECRET_KEY"], "HS256"
                )
                oldSession = self.client.table("Sessions") \
                    .select("userId, email, sessionStartTime, expiresAt") \
                    .eq("accessToken", token) \
                    .limit(1) \
                    .execute().data
                if oldSession:
                    sess = oldSession[0]
                    now = str(datetime.datetime.now(datetime.timezone.utc))
                    self.client.table("Sessions").upsert({
                        "userId": sess["userId"],
                        "email": sess["email"],
                        "accessToken": refreshedAccessToken,
                        "sessionStartTime": sess.get("sessionStartTime", now),
                        "lastActivity": now,
                        "createdAt": now,
                        "expiresAt": sess.get("expiresAt", now),
                    }, on_conflict="accessToken").execute()

            profileResponse = {
                "userId": record.get("userId"),
                "userName": record.get("fullName"),
                "email": record.get("email"),
                "profileImage": record.get("profileImage") or DEFAULT_PROFILE_IMAGE,
                "company": record.get("companyName"),
                "position": record.get("role"),
                "bio": record.get("profileBio"),
                "credits": creditsView,
                "plan": {
                    "planType": freshPlanType,
                    "status": currentStatus,
                    "planExpire": expiryStr,
                    "nextBilling": nextBilling,
	                    "subscribedExperts": planFields["subscribedExperts"],
	                    "domainCount": planFields["domainCount"],
	                    "pendingRemovals": planFields["pendingRemovals"],
                    "subscriptionDaysLeft": subscriptionDaysLeft,
                    "billingMode": subscription.get("billing_mode"),
                    "renewalDueAt": subscription.get("renewal_due_at"),
                    **subscriptionDisplayFacts(subscription),
                }
            }
            if '_subscriptionSnapshot' in subscription:
                profileResponse['subscription'] = profileResponse['plan'].pop('subscription')
            if refreshedAccessToken:
                profileResponse["accessToken"] = refreshedAccessToken
            return profileResponse
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(
                e,
                uiMessage="Failed to retrieve user profile. Try again later."
            )
            logger.error(exception)
            raise exception
        
    def editUserProfile(
        self,
        userName: str | None,
        company: str | None,
        position: str | None,
        bio: str | None,
        profileImage: bytes | None,
        profileImageFilename: str | None,
        token: str,
        revertToDefault: bool = False
    ) -> dict:
        """
        Update user profile details in the Users table. Optionally upload profile image to Supabase storage.

        Args:
            userName (str | None): User's display name.
            company (str | None): User's company name.
            position (str | None): User's position/role.
            bio (str | None): User's profile bio.
            profileImage (bytes | None): Raw bytes of the profile image file, or None if not uploading.
            profileImageFilename (str | None): Original filename of the uploaded image, or None.
            token (str): JWT token for user authentication.

        Returns:
            dict: Dictionary containing the updated user profile fields.

        Raises:
            CustomException:
                401 - User not authenticated
                404 - User not found
                500 - Failed to update user profile
        """
        try:
            decodedToken = jwt.decode(
                token,
                os.environ["SECRET_KEY"],
                algorithms=["HS256"]
            )
            userId = decodedToken["userId"]
            existingUser = self.client.table("Users") \
                .select("userId") \
                .eq("userId", userId) \
                .execute().data
            if not existingUser:
                raise CustomException(
                    ValueError("User not found"),
                    statusCode=404,
                    uiMessage="User profile not found."
                )
            updateData = {}
            if userName is not None:
                updateData["fullName"] = userName
            if company is not None:
                updateData["companyName"] = company
            if position is not None:
                updateData["role"] = position
            if bio is not None:
                updateData["profileBio"] = bio
            if revertToDefault:
                updateData["profileImage"] = DEFAULT_PROFILE_IMAGE
            elif profileImage and profileImageFilename:
                fileExtension = os.path.splitext(profileImageFilename)[-1]
                storagePath = f"{userId}{fileExtension}"
                self.client.storage.from_("userProfileImages").upload(
                    path=storagePath,
                    file=profileImage,
                    file_options={"upsert": "true"}
                )
                profileImageUrl = f"{os.environ['SUPABASE_URL']}/storage/v1/object/public/userProfileImages/{storagePath}"
                updateData["profileImage"] = profileImageUrl
            if updateData:
                self.client.table("Users").update(updateData).eq("userId", userId).execute()
            updatedUserRecord = self.client.table("Users") \
                .select(
                    "userId",
                    "fullName",
                    "email",
                    "profileImage",
                    "companyName",
                    "role",
	                    "profileBio"
                ) \
                .eq("userId", userId) \
                .execute().data
            record = updatedUserRecord[0]
            subscription = self._getCanonicalSubscription(userId)
            subscriptionDaysLeft = self._refreshLifecycleSnapshot(userId, subscription)
            planFields = toApiPlanFields(subscription)
            expiryStr = subscription.get("current_period_end")
            currentStatus = self._mapSubscriptionStatusForProfile(subscription.get("status"))
            nextBilling = None
            if currentStatus == "ACTIVE":
                nextBilling = subscription.get("renewal_due_at") or expiryStr
            profileResponse = {
                "userId": record.get("userId"),
                "userName": record.get("fullName"),
                "email": record.get("email"),
                "profileImage": record.get("profileImage") or DEFAULT_PROFILE_IMAGE,
                "company": record.get("companyName"),
                "position": record.get("role"),
                "bio": record.get("profileBio"),
                "plan": {
                    "planType": self._mapBillingModeToPlanType(
                        subscription.get("billing_mode"),
                        subscription.get("status"),
                    ),
                    "status": currentStatus,
                    "planExpire": expiryStr,
                    "nextBilling": nextBilling,
	                    "subscribedExperts": planFields["subscribedExperts"],
	                    "domainCount": planFields["domainCount"],
	                    "pendingRemovals": planFields["pendingRemovals"],
                    "subscriptionDaysLeft": subscriptionDaysLeft,
                    "billingMode": subscription.get("billing_mode"),
                    "renewalDueAt": subscription.get("renewal_due_at"),
                    **subscriptionDisplayFacts(subscription),
                }
            }
            if '_subscriptionSnapshot' in subscription:
                profileResponse['subscription'] = profileResponse['plan'].pop('subscription')
            return profileResponse
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(
                e,
                uiMessage="Failed to update user profile. Try again later."
            )
            logger.error(exception)
            raise exception

managementService = ManagementService()
