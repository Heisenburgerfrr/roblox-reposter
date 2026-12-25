"""Instagram Reels publisher using Azure Blob Storage SAS URL staging."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from azure.storage.blob import (
    BlobSasPermissions,
    BlobServiceClient,
    ContentSettings,
    generate_blob_sas,
)

from config import AccountConfig, get_secret

logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"


def _upload_temp_blob(video_path: Path) -> tuple[BlobServiceClient, str, str, str]:
    """Upload MP4 to Azure Blob Storage and return (client, container, blob_name, sas_url)."""
    conn_str = get_secret("AZURE_STORAGE_CONNECTION_STRING")
    if not conn_str:
        raise RuntimeError("AZURE_STORAGE_CONNECTION_STRING is not configured.")

    container = get_secret("AZURE_STORAGE_CONTAINER", "ig-staging")
    blob_name = f"reel_{uuid.uuid4().hex}.mp4"

    client = BlobServiceClient.from_connection_string(conn_str)
    blob_client = client.get_blob_client(container=container, blob=blob_name)

    with video_path.open("rb") as data:
        blob_client.upload_blob(
            data,
            overwrite=True,
            content_settings=ContentSettings(content_type="video/mp4"),
        )

    sas_token = generate_blob_sas(
        account_name=client.account_name,
        container_name=container,
        blob_name=blob_name,
        account_key=client.credential.account_key,
        permission=BlobSasPermissions(read=True),
        expiry=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    sas_url = f"{blob_client.url}?{sas_token}"
    logger.info("Uploaded temp blob %s/%s (1h SAS)", container, blob_name)
    return client, container, blob_name, sas_url


def _delete_temp_blob(client: BlobServiceClient, container: str, blob_name: str) -> None:
    try:
        client.get_blob_client(container=container, blob=blob_name).delete_blob(
            delete_snapshots="include"
        )
        logger.info("Deleted temp blob %s/%s", container, blob_name)
    except Exception as exc:
        logger.warning("Could not delete temp blob %s/%s: %s", container, blob_name, exc)


def publish_reel(account: AccountConfig, video_path: Path, caption: str = "") -> tuple[str, str]:
    """
    Publish a Reel via Instagram Graph API.
    Returns (media_id, permalink).
    """
    ig_user_id = get_secret(account.ig_user_id_env)
    access_token = get_secret(account.access_token_env)
    if not ig_user_id or not access_token:
        raise RuntimeError(
            f"Missing Instagram credentials for '{account.key}' "
            f"({account.ig_user_id_env} / {account.access_token_env})."
        )

    client, container, blob_name, sas_url = _upload_temp_blob(video_path)
    try:
        # 1. Create media container
        create_resp = requests.post(
            f"{GRAPH_BASE}/{ig_user_id}/media",
            data={
                "media_type": "REELS",
                "video_url": sas_url,
                "caption": caption,
                "share_to_feed": "true",
                "access_token": access_token,
            },
            timeout=60,
        )
        create_resp.raise_for_status()
        creation_id = create_resp.json().get("id")
        if not creation_id:
            raise RuntimeError(f"Instagram container creation returned no ID: {create_resp.text}")

        # 2. Poll processing status
        for attempt in range(36):  # up to ~6 minutes
            time.sleep(10)
            status_resp = requests.get(
                f"{GRAPH_BASE}/{creation_id}",
                params={"fields": "status_code,status", "access_token": access_token},
                timeout=30,
            )
            status_resp.raise_for_status()
            payload = status_resp.json()
            code = payload.get("status_code")
            logger.info("IG container %s status (%d): %s", creation_id, attempt + 1, code)
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram processing failed: {payload}")
        else:
            raise TimeoutError(f"Instagram container {creation_id} timed out waiting for FINISHED.")

        # 3. Publish container
        pub_resp = requests.post(
            f"{GRAPH_BASE}/{ig_user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": access_token},
            timeout=60,
        )
        pub_resp.raise_for_status()
        media_id = str(pub_resp.json().get("id", ""))

        # 4. Fetch permalink (best-effort)
        permalink = f"https://www.instagram.com/"
        if media_id:
            try:
                link_resp = requests.get(
                    f"{GRAPH_BASE}/{media_id}",
                    params={"fields": "permalink", "access_token": access_token},
                    timeout=30,
                )
                if link_resp.ok:
                    permalink = link_resp.json().get("permalink", permalink)
            except Exception:
                pass

        return media_id, permalink
    finally:
        _delete_temp_blob(client, container, blob_name)
