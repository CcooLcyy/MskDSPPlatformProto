"""固定远程客户端的线格式兼容契约，不代替三端业务及设备联调。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "mskdsp.platform.remote.v1"


class RemoteWireCompatibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("protoc")
        if not compiler:
            raise RuntimeError("未找到 protoc，不能把未执行协议检查视为测试通过")
        with tempfile.TemporaryDirectory() as temporary:
            descriptor = Path(temporary) / "remote.pb"
            subprocess.run(
                [compiler, "--proto_path=.", f"--descriptor_set_out={descriptor}",
                 "platform/v1/remote.proto", "platform/v1/backup.proto",
                 "platform/v1/vertical_credentials.proto"],
                cwd=ROOT, check=True, capture_output=True,
            )
            descriptors = descriptor_pb2.FileDescriptorSet.FromString(descriptor.read_bytes())
        cls.pool = descriptor_pool.DescriptorPool()
        for file in descriptors.file:
            cls.pool.Add(file)

    def message(self, name):
        return message_factory.GetMessageClass(
            self.pool.FindMessageTypeByName(f"{PACKAGE}.{name}")
        )

    # 纵密登录值只通过独立单角色接口获取，变更回执不携带登录值。
    def test_vertical_credentials_separate_versions_and_receipts(self):
        namespace = "mskdsp.platform.vertical.v1"
        service = self.pool.FindServiceByName(f"{namespace}.VerticalCredentialService")
        self.assertEqual(set(service.methods_by_name), {
            "GetCredential", "PutCredential", "InvalidateCredential", "ResetBinding",
        })
        for method in service.methods:
            self.assertFalse(method.client_streaming or method.server_streaming)
            self.assertNotIn("password", method.input_type.fields_by_name)
            if method.name == "GetCredential":
                self.assertIn("auth_value", method.output_type.fields_by_name)
                self.assertEqual(method.output_type.fields_by_name["verified_at_ms"].number, 9)
                continue
            self.assertEqual(method.output_type.full_name, f"{namespace}.CredentialReceipt")
            self.assertNotIn("auth_value", method.output_type.fields_by_name)
            self.assertNotIn("username", method.output_type.fields_by_name)
            fields = method.input_type.fields_by_name
            if method.name == "PutCredential":
                self.assertEqual(fields["confirmed_at_ms"].number, 8)
            self.assertIn("request_id", fields)
            self.assertIn("expected_generation", fields)
            if method.name == "ResetBinding":
                self.assertIn("expected_administrator_revision", fields)
                self.assertIn("expected_operator_revision", fields)
            else:
                self.assertIn("expected_revision", fields)

    # 旧设备列表沿用原连接，新列表添加来源位，既有服务和设备 ID 不变。
    def test_field_relay_device_source(self):
        device = self.message("Device")
        old = bytes.fromhex("0a016418013203737368")
        row = device.FromString(old)
        self.assertTrue(row.online)
        self.assertFalse(row.via_relay)
        row.via_relay = True
        self.assertEqual(row.SerializeToString(), old + b"\x48\x01")
        self.assertEqual((row.device_id, list(row.services)), ("d", ["ssh"]))

    # 中继两端用同一独立双向流服务，外层只含路由、随机数和密文。
    def test_field_relay_streams_and_packet(self):
        service = self.pool.FindServiceByName(f"{PACKAGE}.FieldRelayService")
        self.assertEqual(set(service.methods_by_name), {"ConnectRelay", "AttachRelay"})
        for method in service.methods:
            self.assertTrue(method.client_streaming and method.server_streaming)
            self.assertEqual(method.input_type.full_name, f"{PACKAGE}.RelayPacket")
            self.assertEqual(method.output_type.full_name, f"{PACKAGE}.RelayPacket")
        packet = self.message("RelayPacket")
        self.assertEqual([f.name for f in packet.DESCRIPTOR.fields],
                         ["device_id", "nonce", "tunnel_id", "sealed"])
        golden = bytes.fromhex("0a0164120200ff1a017422028000")
        value = packet(device_id="d", nonce=b"\x00\xff", tunnel_id="t", sealed=b"\x80\x00")
        self.assertEqual(value.SerializeToString(), golden)
        self.assertEqual(packet.FromString(golden), value)

    # 两条上传路径和预演均使用有序密文流，真正应用只接受一份确认许可。
    def test_backup_stream_and_permit_contract(self):
        for service, streaming in {
            "BackupService": {"UploadBackup": (True, False), "PrepareRestore": (False, True),
                              "GetRestoreSupplement": (False, True)},
            "BackupRelayService": {"ExportBackup": (False, True), "PreviewRestore": (True, False)},
        }.items():
            methods = self.pool.FindServiceByName(f"{PACKAGE}.{service}").methods_by_name
            for name, flags in streaming.items():
                method = methods[name]
                self.assertEqual((method.client_streaming, method.server_streaming), flags)
                frame = method.input_type if flags[0] else method.output_type
                self.assertEqual(frame.full_name, PACKAGE + ".BackupFrame")
        self.assertEqual(methods["ApplyRestore"].input_type.full_name, PACKAGE + ".RestorePermit")
        permit = self.message("RestorePermit")(confirmation=b"c", mac=b"m")
        self.assertEqual(permit.SerializeToString(), b"\x0a\x01c\x12\x01m")

    # 原网络位不会隐式选择调度和装置覆盖，两项分别进入确认许可。
    def test_backup_scope_and_availability(self):
        confirmation = self.message("RestoreConfirmation").FromString(b"\x30\x01")
        self.assertTrue(confirmation.include_network)
        self.assertFalse(confirmation.include_dispatch or confirmation.include_vertical)
        confirmation.include_dispatch = True
        confirmation.include_vertical = True
        self.assertEqual(confirmation.SerializeToString(), b"\x30\x01\x38\x01\x40\x01")
        for kind in ("BackupHeader", "BackupRecord", "BackupStatus", "RestorePreview"):
            message = self.message(kind)(address_state="ready", device_state="unavailable")
            self.assertEqual(self.message(kind).FromString(message.SerializeToString()), message)

    # 设备页与版本页分开传输，排除目标不能改变旧客户端的单设备过滤语义。
    def test_backup_device_page_is_distinct_from_snapshot_history(self):
        methods = self.pool.FindServiceByName(f"{PACKAGE}.BackupService").methods_by_name
        for name, request, response in (
            ("ListBackupDevices", "BackupDeviceQuery", "BackupDeviceList"),
            ("ListBackups", "BackupQuery", "BackupList"),
        ):
            method = methods[name]
            self.assertFalse(method.client_streaming or method.server_streaming)
            self.assertEqual(method.input_type.full_name, f"{PACKAGE}.{request}")
            self.assertEqual(method.output_type.full_name, f"{PACKAGE}.{response}")
        query = self.message("BackupDeviceQuery")(
            exclude_device_id="d", search="s", limit=20, offset=40,
        )
        self.assertEqual(query.SerializeToString(), bytes.fromhex("0a016412017318142028"))
        self.assertEqual(self.message("BackupQuery")(device_id="d").SerializeToString(),
                         bytes.fromhex("0a0164"))
        page = self.message("BackupDeviceList")(
            devices=[self.message("BackupDevice")(
                device_id="d", device_sn="01", display_name="n",
                last_backup_at_ms=150, backup_count=21, retired=True,
            )], has_more=True,
        )
        self.assertEqual(page.SerializeToString(),
                         bytes.fromhex("0a110a0164120230311a016e209601281530011001"))

    # 旧平台缺少设备编号，新平台用字段 8 返回原值，连接和授权身份保持不变。
    def test_device_serial_is_an_additive_string_on_the_authorized_list(self):
        device = self.message("Device")
        legacy = bytes.fromhex("0a016412016e18012001280132037373683a027631")
        record = device.FromString(legacy)
        self.assertEqual(record.device_sn, "")
        self.assertEqual((record.device_id, record.display_name), ("d", "n"))
        self.assertTrue(record.online and record.allow_grpc and record.allow_ssh)
        self.assertEqual(list(record.services), ["ssh"])
        self.assertEqual(record.agent_version, "v1")
        record.device_sn = "000123"
        self.assertEqual(record.SerializeToString(), legacy + b"\x42\x06" + b"000123")
        for request in ("DeviceHello", "TunnelOpen"):
            self.assertNotIn("device_sn", self.message(request).DESCRIPTOR.fields_by_name)

    # 固定客户端已知的二进制载荷标记，保证零字节/非UTF8数据不被文本转换。
    def test_binary_data_golden_wire(self):
        frame_type = self.message("TunnelFrame")
        golden = bytes.fromhex("220400ff0d0a")
        frame = frame_type.FromString(golden)
        self.assertEqual(frame.WhichOneof("payload"), "data")
        self.assertEqual(frame.data, b"\x00\xff\r\n")
        self.assertEqual(frame_type(data=b"\x00\xff\r\n").SerializeToString(), golden)

    # 半关闭与完整关闭必须能由旧客户端区分，不能复用字段号。
    def test_half_close_and_close_are_distinct(self):
        frame_type = self.message("TunnelFrame")
        half = frame_type.FromString(bytes.fromhex("2a00"))
        closed = frame_type.FromString(bytes.fromhex("3200"))
        self.assertEqual(half.WhichOneof("payload"), "half_close")
        self.assertEqual(closed.WhichOneof("payload"), "close")
        self.assertNotEqual(half.SerializeToString(), closed.SerializeToString())

    # 首帧服务选择固定为命名目标，不能退化为客户端指定现场网络地址。
    def test_open_target_golden_wire(self):
        frame_type = self.message("TunnelFrame")
        frame = frame_type.FromString(bytes.fromhex("0a080a01641203737368"))
        self.assertEqual(frame.open.device_id, "d")
        self.assertEqual(frame.open.service, "ssh")
        self.assertEqual([f.name for f in frame.open.DESCRIPTOR.fields], ["device_id", "service"])

    # 固定四个外部RPC路径及双向流语义，防止单边生成可编译但不可互通的接口。
    def test_public_rpc_paths_and_streaming(self):
        expected = {
            "DeviceAccessService": {"ConnectDevice": (True, True), "AttachTunnel": (True, True)},
            "RemoteAccessService": {"ListDevices": (False, False), "OpenTunnel": (True, True)},
        }
        for name, methods in expected.items():
            service = self.pool.FindServiceByName(f"{PACKAGE}.{name}")
            actual = {method.name: (method.client_streaming, method.server_streaming)
                      for method in service.methods}
            self.assertEqual(actual, methods)

    # 未知未来字段在旧客户端往返时保留，保证只增字段的兼容扩展。
    def test_unknown_field_survives_old_client_roundtrip(self):
        wire = bytes.fromhex("220100a00607")
        self.assertEqual(self.message("TunnelFrame").FromString(wire).SerializeToString(), wire)


if __name__ == "__main__":
    unittest.main()
