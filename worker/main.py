"""
FastAPI entrypoint for the legacy worker service.

This service controls the campaign runner and exposes campaign start/stop/log
endpoints. The current Accounts / Proxies runtime lives behind `agent.main`.
"""

from typing import List, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import database
from .campaign_runner import CampaignRunner


app = FastAPI(title="Insta CLI Outbound Worker", version="0.1.0")

runner = CampaignRunner()


@app.on_event("startup")
async def on_startup() -> None:
    await database.init_db()


class StartPayload(BaseModel):
    accounts: Optional[List[str]] = None


@app.post("/start-campaign")
async def start_campaign(payload: StartPayload) -> dict:
    """Start a DM campaign using the given accounts or all accounts if omitted."""
    all_accounts = await database.get_accounts()
    selected_accounts: List[dict] = []

    if payload.accounts:
        usernames_set = set(payload.accounts)
        for account in all_accounts:
            if account["username"] in usernames_set:
                selected_accounts.append(account)
    else:
        selected_accounts = all_accounts

    if not selected_accounts:
        raise HTTPException(status_code=400, detail="No accounts available to start campaign")

    return await runner.start_campaign(selected_accounts)


@app.post("/stop")
async def stop_campaign() -> dict:
    """Stop the currently running campaign."""
    return await runner.stop()


@app.get("/logs")
async def get_logs() -> dict:
    """Retrieve and clear the log buffer."""
    return {"logs": await runner.drain_logs()}
