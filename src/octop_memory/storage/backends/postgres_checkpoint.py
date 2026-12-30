"""LangGraph PostgreSQL saver with compatibility for legacy integer versions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langgraph.checkpoint.postgres import PostgresSaver

from octop_memory.storage.backends.checkpoint_retention import CheckpointMessageError, unwrap_messages_snapshot

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata, CheckpointTuple

_LEGACY_SUFFIX = ".legacy"


def _version_for_graph(version: str | int | float) -> str | int | float:
    if isinstance(version, int):
        return f"{version:032}{_LEGACY_SUFFIX}"
    return version


def _version_for_storage(version: str | int | float) -> str | int | float:
    if isinstance(version, str) and version.endswith(_LEGACY_SUFFIX):
        return int(version.removesuffix(_LEGACY_SUFFIX))
    return version


class CompatiblePostgresSaver(PostgresSaver):
    """Give LangGraph comparable versions while keeping legacy blob keys on disk."""

    def _load_checkpoint_tuple(self, value: dict[str, Any]) -> CheckpointTuple:
        # The native saver resolves the original blob keys before normalization.
        result = super()._load_checkpoint_tuple(value)
        checkpoint = result.checkpoint
        # LangGraph stores True inline until the versioned snapshot blob replaces it.
        # A failed resume may also have checkpointed that marker inside a snapshot.
        if unwrap_messages_snapshot(checkpoint["channel_values"].get("messages")) is True:
            raise CheckpointMessageError("PostgreSQL message snapshot could not be restored")
        checkpoint["channel_versions"] = {
            key: _version_for_graph(version) for key, version in checkpoint["channel_versions"].items()
        }
        checkpoint["versions_seen"] = {
            node: {key: _version_for_graph(version) for key, version in versions.items()}
            for node, versions in checkpoint["versions_seen"].items()
        }
        return result

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        stored = checkpoint.copy()
        stored["channel_versions"] = {
            key: _version_for_storage(version) for key, version in checkpoint["channel_versions"].items()
        }
        stored["versions_seen"] = {
            node: {key: _version_for_storage(version) for key, version in versions.items()}
            for node, versions in checkpoint["versions_seen"].items()
        }
        return super().put(
            config, stored, metadata, {key: _version_for_storage(version) for key, version in new_versions.items()}
        )
