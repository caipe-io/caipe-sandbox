"""Bridge an admitted OpenShell workload's loopback TCP relay to a preview socket."""

import socket
import threading

import grpc
from fastapi import HTTPException
from openshell._proto import openshell_pb2 as pb

from ..preview_target import PreviewTarget
from .client import failure


def admitted_workload(backend, cr):
    pod = backend.workload(cr)
    if pod.spec.host_network or pod.metadata.deletion_timestamp:
        raise HTTPException(409, "OpenShell workload is unavailable")
    pod_uid = pod.metadata.uid
    return pod_uid, backend.ready(cr, pod_uid)


def target(backend, sandbox):
    cr = sandbox.reference
    pod_uid, native = admitted_workload(backend, cr)
    instance = native.status.configuration_admission.instance_id

    def connect(port):
        sock = forward(
            backend.client.stub, native.metadata.workspace, native.metadata.name, port
        )
        try:
            # ForwardTcp addresses a workspace and name. Confirm the original binding
            # after the gateway accepts the stream and before releasing any app bytes.
            current = backend.ready(cr, pod_uid)
            if current.status.configuration_admission.instance_id != instance:
                raise HTTPException(409, "OpenShell supervisor identity changed")
        except BaseException:
            sock.close()
            raise
        return sock

    return PreviewTarget(f"{pod_uid}/{native.metadata.id}/{instance}", connect)


def forward(stub, workspace, name, port):
    local, relay = socket.socketpair()
    init = pb.TcpForwardInit(
        workspace=workspace,
        sandbox=name,
        tcp=pb.TcpRelayTarget(host="127.0.0.1", port=port),
    )

    call = None

    def frames():
        yield pb.TcpForwardFrame(init=init)
        try:
            while chunk := relay.recv(64 * 1024):
                yield pb.TcpForwardFrame(data=chunk)
        except OSError:
            pass
        finally:
            if call is not None:
                call.cancel()

    def receive():
        try:
            for frame in call:
                if frame.WhichOneof("payload") != "data":
                    break
                relay.sendall(frame.data)
        except (grpc.RpcError, OSError):
            pass
        finally:
            call.cancel()
            try:
                relay.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            relay.close()

    try:
        call = stub.ForwardTcp(frames(), timeout=300)
        # A stream may stay open for the preview lifetime, but opening it is bounded.
        deadline = threading.Timer(8, call.cancel)
        deadline.start()
        try:
            call.initial_metadata()
            if not call.is_active() and call.code() != grpc.StatusCode.OK:
                raise failure(call)
        finally:
            deadline.cancel()
        threading.Thread(target=receive, name="openshell-preview", daemon=True).start()
        return local
    except BaseException as exc:
        if call is not None:
            call.cancel()
        local.close()
        relay.close()
        if isinstance(exc, grpc.RpcError):
            raise failure(exc) from None
        raise
