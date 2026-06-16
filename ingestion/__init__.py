"""Offline ingestion pipelines for slow-moving bulk datasets.

These jobs run on a schedule (not at request time) and produce immutable,
versioned snapshots consumed read-only by the data-tool layer. See design.md §5.
"""
