"""Workbench Reloaded client: ``wb.run(command, **params).result()``.

The package holds two layers. The client (``wb``, ``wb.client``, ``wb.types``, ``wb.config`` and what they import:
``wb.deployment``) speaks HTTP to /v1 with the standard library only, and imports nothing of the daemon, the host
runner or the modules; tests/test_layering.py keeps it so. Every other module of the package is a verb of the ``wb``
CLI, many of them host-side (wb up, deploy, gc, gpu, play, land, work, setup), which use the tree they run from
(wb_core, wb_host, orthrus_tools) and so run only from a checkout or a release, never from the client alone. The
Node/TypeScript, Java and PowerShell SDKs are clients only."""

from .client import (ApprovalRequired, Client, Envelope, Job, WbError, connect, run)

__version__ = "0.1.0"
__all__ = ["ApprovalRequired", "Client", "Envelope", "Job", "WbError", "connect", "run", "__version__"]
