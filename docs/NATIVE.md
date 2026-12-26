# Native desktop sessions · fast.2

The Python SDK exposes two capture sources. `HyperVSource` retains the earlier Pillow protocol. `NativeSource` uses a different two-lane protocol with DXGI, native UI Automation and guarded input. Choose one source per session. The HTTP API is unchanged.

## Deployment

The native agent targets one authorized, interactive Windows desktop at 1024×768 on one monitor. It requires 64-bit Windows PowerShell 5.1, .NET Framework, UIAutomationCore and DXGI desktop duplication. The VM must already have the target application in the foreground. The agent exits on a change of foreground, display scope or interactive session. It never launches or closes applications.

On the host install `.[fast]` and the [hv-duplex](https://github.com/cells114514/hv-duplex) Python package, tested with revision 5c3059e and Python 3.12. Use a dedicated Hyper-V Socket service registration. A trusted deployment callback must start a fresh guest process and return after startup admission. Do not wait for its exit in this callback. Protect screenshots, the one-use ticket and job records. Do not expose the command channel to a model.

The packaged guest source is available at `acma_controller.fast_native.GUEST`. Deliver it through your trusted provisioning path and verify its digest before executing. Run this in the interactive guest process. The private launcher supplies the source path, service GUID, generation (Base64 of Python UUID.bytes, in network order), Base64 key, target process ID and decimal window handle.

```powershell
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition ([IO.File]::ReadAllText($sourcePath)) -ReferencedAssemblies System.dll,System.Core.dll,System.Windows.Forms.dll,System.Drawing.dll
[NativeDesktop]::Run($service, $generationBase64, $keyBase64, [int]$targetPid, [long]$targetHwnd)
```

Each generation is single use. The host binds the configured VM, checks the peer partition, and authenticates both ordered lanes. The first native observation verifies the target. Startup and teardown of the service registration, guest shell and application belong to the deployment layer. Confirm the guest exit receipt separately. A failed bootstrap must not start a second writer.

## Calling the SDK

This example takes a running, resumed Controller, preloaded model and vision adapters, and a deployment callback. For the model setup see [FAST](FAST.md). A shadow session still reads the desktop and UIA tree. Enable execution only after reviewing the intended target and application policy.

```python
import secrets
import uuid
from acma_controller.fast_native import NativeSource

def run_tab(controller, service, launch_guest, pid, hwnd, model, vision, execute=False):
    key, generation = secrets.token_bytes(32), uuid.uuid4()
    source = NativeSource.accept(
        controller.config.vm_id, service, generation, key, target=(pid, hwnd),
        launch=lambda: launch_guest(service, generation.bytes, key, pid, hwnd),
    )
    try:
        with controller.fast(source, model, vision=vision, execute=execute) as session:
            future = session.submit(pid=pid, window_id=hwnd, label="查看",
                                    goal="Click the View ribbon tab (查看).",
                                    expected_value="True", seconds=10)
            return future.result(timeout=13)
    finally:
        source.close()
```

Use one new foreground session per application. Supported controls are visible, enabled tabs, tree items and checkboxes with a unique label. The bounded snapshot covers those controls only. More than 640 descendants causes refusal. The caller supplies the expected property value, for example `"True"` for a selected tab or `"1"` for a checked box. Omitting it yields an observation without a task success verdict.

## Timing and result contract

- DXGI delivers full JPEGs and atlases of changed 64×64 tiles on the data lane. Every delta is applied before dropping superseded frames. A timeout can trigger a fresh GDI capture after a readback or during inactivity. Heartbeats never renew a frame. A dropped packet invalidates the stream.
- The local model identifies a candidate inside a UIA rectangle. The host rechecks the current frame, elapsed budget, policy and snapshot identity in the Worker. The guest accepts only an index in its last unconsumed snapshot, checks the actual hit using ElementFromPoint, process, bounds, state, foreground and occlusion, and injects one click at the validated center. The snapshot expires after 500 ms. The command channel has no general pixel, keyboard or shell operation.
- The host exposes a bounded queue of the last 32 ACKs via `source.acks`. After SendInput returns, the Worker records the click as `unverified`. The guest waits up to 300 ms for a selection or toggle notification, then independently enumerates UIA, including when the event is missing. Events are retained in `source.events`. An event token identifies the active command at callback time, so a late callback alone cannot prove causation.
- The original task ID links preflight, action and readback in SQLite. The readback carries `parent_action_id`. Use `verified` for the requested state, `event_matched` for event agreement, and `action.id` for reconciliation. The action receipt remains separate from observed effect. Never replay a command after timeout, lost ACK or missing readback. One action may be in flight. Continuous capture and event reception overlap inference and verification.
- Guest timestamps in microseconds are comparable only to guest timestamps. Host submit and ACK use perf_counter_ns. A click ACK does not establish rendering or loading of downstream content. The same UIA provider supplies both the callback and the independent property query.

## Tests

[Hyper-V 实机延迟、成功率与测量范围](NATIVE-RESULTS.md)

Run `python -m unittest discover -s tests` with Pillow and hv-duplex installed. The native socket-pair tests simulate the guest and exercise actual SDK admission, Worker, ledger and both lanes. Faults include an event from an older command, unchanged state despite notification and lost readback. The Windows guest can be compile-checked separately with .NET Framework csc using /target:library.
