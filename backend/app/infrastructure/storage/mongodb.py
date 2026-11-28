from pymongo.asynchronous.mongo_client import AsyncMongoClient
from pymongo.errors import ConnectionFailure
from typing import Optional
import logging
from app.core.config import get_settings
from functools import lru_cache

logger = logging.getLogger(__name__)

class MongoDB:
    def __init__(self):
        self._client: Optional[AsyncMongoClient] = None
        self._settings = get_settings()
    
    async def initialize(self) -> None:
        """Initialize MongoDB connection.

        Serverless reality (Vercel): Atlas handshakes are sometimes flaky and
        the first attempt can time out. The caller retries — so on failure we
        MUST discard the half-initialised client. Reusing a dead client makes
        every later retry fail instantly with "connection is already closed"
        (its connection pool/monitors are already dead), which turned the
        old retry loop into a permanent "API is starting" state.
        """
        if self._client is not None:
            return

        try:
            client_kwargs = {
                # Explicit, generous timeouts: Atlas free-tier clusters in a
                # far region can take >20 s for the first TLS handshake.
                "serverSelectionTimeoutMS": 45000,
                "connectTimeoutMS": 30000,
                "socketTimeoutMS": 30000,
                "retryWrites": True,
            }
            if self._settings.mongodb_username and self._settings.mongodb_password:
                self._client = AsyncMongoClient(
                    self._settings.mongodb_uri,
                    username=self._settings.mongodb_username,
                    password=self._settings.mongodb_password,
                    **client_kwargs,
                )
            else:
                self._client = AsyncMongoClient(
                    self._settings.mongodb_uri,
                    **client_kwargs,
                )
            await self._client.admin.command('ping')
            logger.info("Successfully connected to MongoDB")
        except Exception as e:
            # Close and NULL the client so the caller's next retry attempt
            # constructs a FRESH one instead of reusing a dead pool.
            try:
                if self._client is not None:
                    await self._client.close()
            except Exception:
                pass
            self._client = None
            logger.error(f"Failed to connect to MongoDB: {str(e)}")
            raise
    
    async def shutdown(self) -> None:
        """Shutdown MongoDB connection."""
        if self._client is not None:
            await self._client.close()
            self._client = None
            logger.info("Disconnected from MongoDB")
        get_mongodb.cache_clear()
    
    @property
    def client(self) -> AsyncMongoClient:
        """Return initialized MongoDB client"""
        if self._client is None:
            raise RuntimeError("MongoDB client not initialized. Call initialize() first.")
        return self._client


@lru_cache()
def get_mongodb() -> MongoDB:
    """Get the MongoDB instance."""
    return MongoDB()

