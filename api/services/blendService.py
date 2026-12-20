"""
blendService.py

This module provides the BlendService class, which encapsulates business logic for creating data blends, retrieving data sources, and extracting fields from sources for NubrixAI projects. It interacts with the Supabase client and manages blend configurations and metadata in storage.
"""

__version__ = "1.0.0"
__author__ = "Rauhan Ahmed Siddiqui"
__all__ = ["blendService"] 


from api.commons import updateProjectModifiedAt
from utils.dashboardLock import blendConfigLock
from utils.exceptionHandler import CustomException
from utils.projectStorage import StorageObjectNotFound, readJson
from utils.logger import logger
from api.commons import client
from api.models import (
    CreateDataBlend,
    DeleteDataBlend,
    GetFieldsFromSources
)
import json
import io
import re

_CATEGORICAL_PREFIXES = ("bool", "string", "large_string", "utf8", "large_utf8", "dictionary<")
_DATETIME_PREFIXES = ("timestamp", "date")
_NUMERICAL_PREFIXES = ("int", "uint", "float", "double", "halffloat", "decimal")


def columnKind(typeName: object) -> str | None:
    """The Panel list a metadata column type belongs in: numerical, categorical, datetime, or None for none.

    metadata.json holds the older pandas names (float64, object, datetime64[ns]) or, for tables stored as Parquet,
    the Arrow names tableInfo reports (double, timestamp[us, tz=UTC], date32[day], decimal128(10, 2)), as the
    metadata model copied them; so families are matched by prefix and case is ignored.
    """
    name = str(typeName or "").strip().lower()
    if name in ("object", "category", "str") or name.startswith(_CATEGORICAL_PREFIXES):
        return "categorical"
    if name.startswith(_DATETIME_PREFIXES):
        return "datetime"
    if name.startswith(_NUMERICAL_PREFIXES) and not name.startswith("interval"):  # pandas interval[int64, right]
        return "numerical"
    return None


class BlendService:
    """
    Service class for managing data blending operations.

    Handles creation of data blends, retrieval of data sources, and extraction of fields from sources.
    Interacts with the Supabase client and manages blend configurations and metadata in storage.
    """
    def __init__(self) -> None:
        """
        Initializes the BlendService and sets up the Supabase client.
        """
        logger.info("Initializing Blend Service.")
        self.client = client

    def createDataBlend(self, blendDetails: CreateDataBlend) -> None:
        """
        Create a new data blend configuration for a project.

        Args:
            blendDetails (CreateDataBlend): Details of the blend to create, including tables, join configuration, and blend name.

        Raises:
            CustomException: 503 when another save holds the project's blends, 500 for any other failure.
        """
        try:
            joinConfig = {
                "tables": blendDetails.tables,
                "blendOn": blendDetails.blendOn,
                "joinTypes": blendDetails.joinTypes
            }
            with blendConfigLock(blendDetails.projectId):
                if "blendConfig.json" in [x.get("name") for x in self.client.storage.from_("AnalyticsHub").list(path = blendDetails.projectId, options = {"search": "blendConfig.json"})]:
                    blendConfig = readJson(blendDetails.projectId, "blendConfig.json")
                    blendConfig[blendDetails.blendName] = joinConfig
                else:
                    blendConfig = {blendDetails.blendName: joinConfig}
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(blendConfig, indent=4).encode("utf-8"))
                    buffer.seek(0)
                    _ = self.client.storage.from_("AnalyticsHub").upload(path = f"{blendDetails.projectId}/blendConfig.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
            updateProjectModifiedAt(blendDetails.projectId)
            return
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
    def deleteDataBlend(self, details: DeleteDataBlend) -> None:
        """
        Delete one blend from the project's blendConfig.json.

        Saved charts keep their own tables and joins, so they still work after their blend is deleted.

        Args:
            details (DeleteDataBlend): The project and the name of the blend to delete.

        Raises:
            CustomException: 404 when the project has no such blend, 503 when another save holds the project's
                blends, 500 for any other failure.
        """
        try:
            with blendConfigLock(details.projectId):
                try:
                    blendConfig = readJson(details.projectId, "blendConfig.json")
                except StorageObjectNotFound:
                    blendConfig = {}
                if details.blendName not in blendConfig:
                    raise CustomException(
                        KeyError(f"Blend '{details.blendName}' not found"),
                        statusCode=404,
                        uiMessage="Blend not found."
                    )
                del blendConfig[details.blendName]
                self.client.storage.from_("AnalyticsHub").upload(path = f"{details.projectId}/blendConfig.json", file = json.dumps(blendConfig, indent=4).encode("utf-8"), file_options = {"upsert": "true"})
            updateProjectModifiedAt(details.projectId)
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception

    def getDataSources(self, projectId: str) -> dict:
        """
        Retrieve all data sources (raw tables and blends) for a given project.

        Args:
            projectId (str): The project identifier.

        Returns:
            dict: Dictionary containing blends, raw tables, and blended tables.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            if "blendConfig.json" in [x.get("name") for x in self.client.storage.from_("AnalyticsHub").list(path = projectId, options = {"search": "blendConfig.json"})]:
                blendConfig = readJson(projectId, "blendConfig.json")
                blendedTables = list(blendConfig.keys())
                blends = [
                    {"blendName": x, "tables": blendConfig[x].get("tables"), "joinTypes": blendConfig[x].get("joinTypes"), "blendOn": blendConfig[x].get("blendOn")} for x in blendedTables
                ]
            else:
                blends, blendedTables = list(), list()
            try:
                metadata = readJson(projectId, "metadata.json")
            except StorageObjectNotFound:
                # metadata.json is first written when a table is loaded, so its absence means no tables yet.
                metadata = {}
            rawTables = [k for k, v in metadata.items() if not k.startswith("_") and v.get("isActive", True) is not False]
            dataSources = {
                "blends": blends,
                "rawTables": rawTables,
                "blendedTables": blendedTables
            }
            return dataSources
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
    def getFieldsFromSources(self, details: GetFieldsFromSources) -> dict:
        """
        Extract and categorize fields (numerical, categorical, datetime) from a given data source (raw or blend).

        Args:
            details (GetFieldsFromSources): Details specifying the project and table/source name.

        Returns:
            dict: Dictionary with lists of numerical, categorical, and datetime columns.

        Raises:
            CustomException: 403 for an inactive table, 404 when the project has no such table or blend or a table
                of the blend is gone, 500 for any other failure.
        """
        def notFound(tableName: str) -> CustomException:
            return CustomException(KeyError(tableName), statusCode=404, uiMessage=f"Table '{tableName}' not found.")

        try:
            try:
                metadata = readJson(details.projectId, "metadata.json")
            except StorageObjectNotFound:
                # No table has been loaded yet.
                metadata = {}
            if details.tableName in metadata.keys():
                if metadata[details.tableName].get("isActive", True) is False:
                    raise CustomException(
                        ValueError(f"Table '{details.tableName}' is inactive."),
                        statusCode=403,
                        uiMessage=f"Table '{details.tableName}' is inactive. Activate it first to use it."
                    )
                allFields = metadata[details.tableName]["columns"]
            elif "blendConfig.json" in [x.get("name") for x in self.client.storage.from_("AnalyticsHub").list(path = details.projectId, options = {"search": "blendConfig.json"})]:
                blendConfig = readJson(details.projectId, "blendConfig.json")
                if details.tableName not in blendConfig:
                    raise notFound(details.tableName)
                tablesUsed = blendConfig[details.tableName].get("tables")
                blendOn = blendConfig[details.tableName].get("blendOn")

                # Collect column info for each table
                tableColumns = []
                for table in tablesUsed:
                    if table not in metadata:
                        raise notFound(table)
                    cols = [{"name": col["name"], "type": col.get("type")} for col in metadata[table]["columns"]]
                    tableColumns.append(cols)

                # Simulate merge to determine final column names with suffixes
                resultColumns = list(tableColumns[0])  # Start with first table's columns
                resultColNames = {col["name"] for col in resultColumns}

                for i in range(len(tablesUsed) - 1):
                    joinKeys = blendOn[i] if isinstance(blendOn[i], list) else [blendOn[i]]
                    rightColumns = tableColumns[i + 1]
                    rightColNames = {col["name"] for col in rightColumns}

                    # Find overlapping columns (excluding join keys)
                    overlapping = resultColNames & rightColNames - set(joinKeys)

                    newResultColumns = []
                    for col in resultColumns:
                        if col["name"] in overlapping:
                            newResultColumns.append({"name": col["name"] + "_left", "type": col["type"]})
                        else:
                            newResultColumns.append(col)

                    for col in rightColumns:
                        if col["name"] in joinKeys:
                            newResultColumns.append(col)
                        elif col["name"] in overlapping:
                            newResultColumns.append({"name": col["name"] + "_right", "type": col["type"]})
                        else:
                            newResultColumns.append(col)

                    resultColumns = newResultColumns
                    resultColNames = {col["name"] for col in resultColumns}

                allFields = resultColumns
            else:
                raise notFound(details.tableName)
            columns = {"numerical": [], "categorical": [], "datetime": []}
            leftOut = set()
            for column in allFields:
                kind = columnKind(column.get("type"))
                if kind:
                    columns[kind].append(column["name"])
                else:
                    # Only the family: a nested type such as struct<email: string> carries field names.
                    leftOut.add(re.split(r"[<\[(]", str(column.get("type")), maxsplit=1)[0][:40])
            if leftOut:
                logger.warning(f"Columns of types {sorted(leftOut)} in project {details.projectId} are left out of the Panel axis lists.")
            response = {
                "numericalColumns": columns["numerical"],
                "categoricalColumns": columns["categorical"],
                "datetimeColumns": columns["datetime"]
            }
            return response
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
blendService = BlendService()