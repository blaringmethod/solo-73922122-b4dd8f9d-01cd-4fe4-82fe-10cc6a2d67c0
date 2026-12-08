"""印前校验值班 API / Prepress duty API.

Modules
-------
config    : environment-driven settings
models    : report / alert domain models (报告号、放行/停印结论)
store     : thread-safe in-memory report + alert store with strict ack keying
publisher : the prepress publisher that atomically replaces ONE formal file
inotify_ctypes : minimal ctypes binding to Linux inotify
watchers  : the buggy legacy inode watcher and the replacement-safe watchers
hotfix    : in-process hot-patch manager (blue/green watcher swap)
api       : FastAPI application and routes
main      : uvicorn entrypoint
"""

__version__ = "1.0.0"
