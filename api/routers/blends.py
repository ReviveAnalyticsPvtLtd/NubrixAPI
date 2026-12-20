"""
API router for data blending operations.

This module provides endpoints for creating data blends, retrieving data sources, and fetching fields from sources.
"""
__version__ = "1.0.0"
__author__ = "Rauhan Ahmed Siddiqui"
__all__ = ["router"]


from utils.exceptionHandler import CustomException, raiseHttpException
import asyncio
from api.services.blendService import blendService
from fastapi.responses import ORJSONResponse
from fastapi import APIRouter, Depends
from api.commons import requireProductAccess, requireProjectOwner, requireTrialOrAbove, UserContext
from api.models import (
    GetFieldsFromSources,
    CreateDataBlend,
    DeleteDataBlend
)

router = APIRouter()
"""
Router for blend-related endpoints.
"""
    
@router.post("/createDataBlend")
async def createDataBlend(blendDetails: CreateDataBlend, user: UserContext = Depends(requireTrialOrAbove)):
    """
    Create a new data blend using the provided blend details.

    Args:
        blendDetails (CreateDataBlend): The details required to create a data blend.
        user: UserContext injected after the subscription check.

    Returns:
        ORJSONResponse: Success or error message.
    """
    await asyncio.to_thread(requireProjectOwner, blendDetails.projectId, user)
    try:
        await asyncio.to_thread(blendService.createDataBlend, blendDetails = blendDetails)
        return ORJSONResponse(status_code = 200, content = {"status": "SUCCESS", "message": "Blend created successfully."})
    except CustomException as e:
        raiseHttpException(e)

@router.delete("/deleteDataBlend")
async def deleteDataBlend(details: DeleteDataBlend, user: UserContext = Depends(requireProductAccess)):
    """
    Delete a data blend. Charts already made from it keep working.

    Args:
        details (DeleteDataBlend): The project and the name of the blend to delete.
        user: UserContext injected after session verification.

    Returns:
        ORJSONResponse: Success, 404 when the blend does not exist, or error message.
    """
    await asyncio.to_thread(requireProjectOwner, details.projectId, user)
    try:
        await asyncio.to_thread(blendService.deleteDataBlend, details = details)
        return ORJSONResponse(status_code = 200, content = {"status": "SUCCESS", "message": "Blend deleted successfully."})
    except CustomException as e:
        raiseHttpException(e)

@router.get("/getDataSources")
async def getDataSources(projectId: str, user: UserContext = Depends(requireProductAccess)):
    """
    Retrieve available data sources for a given project.

    Args:
        projectId (str): The ID of the project to fetch data sources for.
        user: UserContext injected after session verification.

    Returns:
        ORJSONResponse: List of data sources or error message.
    """
    await asyncio.to_thread(requireProjectOwner, projectId, user)
    try:
        dataSources = await asyncio.to_thread(blendService.getDataSources, projectId = projectId)
        return ORJSONResponse(status_code = 200, content = dataSources)
    except CustomException as e:
        raiseHttpException(e)

@router.post("/getFieldsFromSources")
async def getFieldsFromSources(details: GetFieldsFromSources, user: UserContext = Depends(requireProductAccess)):
    """
    Get fields from the specified data sources.

    Args:
        details (GetFieldsFromSources): The details specifying which sources to fetch fields from.
        user: UserContext injected after session verification.

    Returns:
        ORJSONResponse: List of fields, 403 for an inactive table, 404 for an unknown one, or error message.
    """
    await asyncio.to_thread(requireProjectOwner, details.projectId, user)
    try:
        response = await asyncio.to_thread(blendService.getFieldsFromSources, details = details)
        return ORJSONResponse(status_code = 200, content = response)
    except CustomException as e:
        raiseHttpException(e)