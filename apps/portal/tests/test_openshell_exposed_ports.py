"""Cross the provider boundary through a real bidirectional gRPC stream."""

import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import grpc
import pytest
from fastapi import HTTPException
from openshell._proto import openshell_pb2 as pb, openshell_pb2_grpc as rpc

from portal.integrations.openshell import preview


@contextmanager
def gateway(handler):
    class Service(rpc.OpenShellServicer):
        ForwardTcp = staticmethod(handler)

    server = grpc.server(ThreadPoolExecutor(max_workers=2))
    rpc.add_OpenShellServicer_to_server(Service(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            yield rpc.OpenShellStub(channel)
    finally:
        server.stop(0).wait(timeout=3)


def test_native_gateway_forward_is_binary_and_cancelled_on_close():
    closed = threading.Event()

    def echo(frames, context):
        init = next(frames).init
        assert init.sandbox == "app" and init.workspace == "workspace"
        assert init.WhichOneof("target") == "tcp"
        assert init.tcp.host == "127.0.0.1" and init.tcp.port == 8080
        assert not init.service_id and not init.authorization_token
        context.add_callback(closed.set)
        context.send_initial_metadata(())
        for frame in frames:
            yield pb.TcpForwardFrame(data=frame.data)

    with gateway(echo) as stub:
        with preview.forward(stub, "workspace", "app", 8080) as sock:
            sock.settimeout(3)
            sock.sendall(b"hello\0\xff")
            assert sock.recv(32) == b"hello\0\xff"
        assert closed.wait(3)


def test_gateway_denial_propagates():
    def deny(frames, context):
        next(frames)
        context.abort(grpc.StatusCode.PERMISSION_DENIED, "denied")
        yield

    with gateway(deny) as stub, pytest.raises(HTTPException) as error:
        preview.forward(stub, "workspace", "app", 8080)
    assert error.value.status_code == 403


def test_new_supervisor_during_stream_setup_closes_socket(monkeypatch):
    from test_openshell import setup_store
    from test_portal import OWNER

    _, store, kube, native = setup_store(runtime_class="", allowed_runtime_classes='[""]')
    vm = store.create(OWNER)
    pod = kube.read_namespaced_pod(vm.name, vm.scope)
    pod.spec = SimpleNamespace(host_network=False)
    pod.metadata.deletion_timestamp = None
    monkeypatch.setattr(kube, "read_namespaced_pod", lambda *args, **kwargs: pod)
    backend = store._backend(vm.record)
    initial = backend.preview_target(vm)
    delivered, peer = socket.socketpair()

    def changed(*args):
        native.sandboxes[
            (vm.scope, vm.name)
        ].status.configuration_admission.instance_id = "replaced"
        return delivered

    monkeypatch.setattr(preview, "forward", changed)
    with peer, pytest.raises(HTTPException, match="OpenShell protection is not ready"):
        initial.open_socket(8080)
    assert delivered.fileno() == -1
