import asyncio
import json
import unittest

from adapter.JusCADAdapter.transport import Adapter, encode
from websockets.asyncio.server import serve


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connections = asyncio.Queue()
        self.dispatched = asyncio.Queue()
        loop = asyncio.get_running_loop()

        async def accept(socket):
            await self.connections.put(socket)
            await socket.wait_closed()

        def wake(call, tool, target, arguments):
            loop.call_soon_threadsafe(self.dispatched.put_nowait, (call, tool, target, arguments))
            return False  # Observed on macOS even when Fusion delivers the event.

        server = await serve(accept, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        self.empty = {"documents": [], "active_document_id": None}
        self.adapter = Adapter(f"ws://127.0.0.1:{port}", "test", self.empty, wake)
        self.adapter.start()
        self.addAsyncCleanup(asyncio.to_thread, self.adapter.stop)
        await self.connect("register")

    async def connect(self, kind, reject=False):
        self.socket = await asyncio.wait_for(self.connections.get(), 5)
        hello = await self.read()
        self.assertEqual(hello["type"], kind)
        if kind == "register":
            self.assertRegex(hello["adapter_build"], r"^[0-9a-f]{64}$")
        if kind == "reconnect":
            self.assertEqual(hello["resume_credential"], "test-credential")
            self.assertEqual(hello["adapter_session_id"], "test-session")
        if reject:
            await self.send("error", code="unknown_session")
            return
        await self.send("registered" if kind == "register" else "reconnected",
                        adapter_session_id="test-session", resume_credential="test-credential")
        documents = await self.read()
        self.assertEqual(documents["type"], "documents")

    async def read(self):
        return json.loads(await asyncio.wait_for(self.socket.recv(), 3))

    async def send(self, kind, **fields):
        await self.socket.send(encode({"type": kind, **fields}))

    async def call(self, call, kind="execute_tool", **fields):
        message = {"run_id": "run", "tool_call_id": call}
        if kind == "execute_tool":
            message.update(tool="get_active_document_name", arguments={})
        await self.send(kind, **(message | fields))
        return await self.read()

    async def dispatched_call(self, expected_tool="get_active_document_name", expected_target=None, expected_arguments=None):
        call, tool, target, arguments = await asyncio.wait_for(self.dispatched.get(), 2)
        self.assertEqual((tool, target), (expected_tool, expected_target))
        self.assertEqual(arguments, expected_arguments or {})
        return call

    async def test_parameter_page_requires_target_and_nonnegative_integer_offset(self):
        tool = "list_parameters"
        for args in ({}, {"offset": True}, {"offset": -1}, {"offset": 0, "extra": 1}):
            reply = await self.call("p", tool=tool, target_document_id="a", arguments=args)
            self.assertEqual(reply["code"], "invalid_arguments")
        self.assertEqual((await self.call("p", tool=tool, arguments={"offset": 0}))["code"], "invalid_arguments")
        await self.call("p", tool=tool, target_document_id="a", arguments={"offset": 100})
        self.assertEqual(await self.dispatched_call(tool, "a", {"offset": 100}), "p")

    async def test_topology_pages_require_body_token_offset_and_target(self):
        args = {"entity_token": "body", "offset": 0}
        for tool in ("list_body_faces", "list_body_edges", "list_body_vertices", "list_body_holes"):
            with self.subTest(tool=tool):
                for invalid in ({}, args | {"offset": True}, args | {"offset": 2**53}, args | {"entity_token": " "}):
                    reply = await self.call(tool, tool=tool, target_document_id="a", arguments=invalid)
                    self.assertEqual(reply["code"], "invalid_arguments")
                self.assertEqual((await self.call(tool, tool=tool, arguments=args))["code"], "invalid_arguments")
                reply = await self.call(tool, tool=tool, target_document_id="a", arguments=args)
                self.assertEqual(reply["type"], "tool_received")
                self.assertEqual(await self.dispatched_call(tool, "a", args), tool)
                self.adapter.finished(tool, {"result": {}})
                self.assertEqual((await self.read())["type"], "tool_result")

    async def test_timeline_page_validates_filter_offset_and_target(self):
        tool = "list_timeline"
        args = {"filter": "issues", "offset": 4}
        for change in ({"filter": "healthy"}, {"offset": -1}, {"offset": True}, {"extra": 1}):
            reply = await self.call("t", tool=tool, target_document_id="a", arguments=args | change)
            self.assertEqual(reply["code"], "invalid_arguments")
        self.assertEqual((await self.call("t", tool=tool, arguments=args))["code"], "invalid_arguments")
        self.assertEqual((await self.call("t", tool=tool, target_document_id="a", arguments=args))["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(tool, "a", args), "t")

    async def test_sketch_inventory_refs_are_an_optional_command_extension(self):
        tool = "list_sketches"
        args = {"filter": "all", "offset": 0}
        for call_id, command, dispatched in (
                ("legacy", {}, args), ("with-refs", {"include_sketch_refs": True}, args | {"include_refs": True})):
            self.assertEqual((await self.call(call_id, tool=tool, target_document_id="a", arguments=args,
                                             **command))["type"], "tool_received")
            self.assertEqual(await self.dispatched_call(tool, "a", dispatched), call_id)
            self.adapter.finished(call_id, {"result": {}})
            self.assertEqual((await self.read())["type"], "tool_result")
        conflict = await self.call("with-refs", tool=tool, target_document_id="a", arguments=args)
        self.assertEqual(conflict["code"], "call_id_conflict")

    async def test_timeline_refs_honor_legacy_and_explicit_feature_capabilities(self):
        tool = "list_timeline"
        args = {"filter": "all", "offset": 0}
        extrude = "adsk::fusion::ExtrudeFeature"
        fillet = "adsk::fusion::FilletFeature"
        hole = "adsk::fusion::HoleFeature"
        chamfer = "adsk::fusion::ChamferFeature"
        shell = "adsk::fusion::ShellFeature"
        patterns = ("adsk::fusion::RectangularPatternFeature", "adsk::fusion::CircularPatternFeature")
        revolve = "adsk::fusion::RevolveFeature"
        mirror = "adsk::fusion::MirrorFeature"
        sweep = "adsk::fusion::SweepFeature"
        loft = "adsk::fusion::LoftFeature"
        combine = "adsk::fusion::CombineFeature"
        split = "adsk::fusion::SplitBodyFeature"
        for call_id, command, kinds in (
                ("legacy", {"include_feature_refs": True}, (extrude,)),
                ("fillets", {"include_feature_refs": True, "feature_ref_types": [extrude, fillet]}, (extrude, fillet)),
                ("expanded", {"include_feature_refs": True, "feature_ref_types": [extrude, fillet, hole, "unsupported"]},
                 (extrude, fillet, hole)),
                ("chamfers", {"include_feature_refs": True, "feature_ref_types": [extrude, fillet, hole, chamfer]},
                 (extrude, fillet, hole, chamfer)),
                ("shells", {"include_feature_refs": True, "feature_ref_types": [extrude, fillet, hole, chamfer, shell]},
                 (extrude, fillet, hole, chamfer, shell)),
                ("patterns", {"include_feature_refs": True, "feature_ref_types": [extrude, *patterns]},
                 (extrude, *patterns)),
                ("feature-definitions", {"include_feature_refs": True,
                                         "feature_ref_types": [extrude, revolve, mirror, sweep, loft, combine, split]},
                 (extrude, revolve, mirror, sweep, loft, combine, split))):
            self.assertEqual((await self.call(call_id, tool=tool, target_document_id="a", arguments=args,
                                             **command))["type"], "tool_received")
            self.assertEqual(await self.dispatched_call(tool, "a", args | {"feature_ref_types": kinds}), call_id)
            self.adapter.finished(call_id, {"result": {}})
            self.assertEqual((await self.read())["type"], "tool_result")

    async def test_motion_accepts_either_sampling_form_and_preserves_order(self):
        tool = "check_motion"
        joint = {"entity_token": "slider", "assembly_path": "Frame:1", "unit": "mm"}
        range_args = {"start": 5, "end": 0, "step": 2}
        ordered = {"positions": [3, 0, 0, 6, 3]}
        for args in ({}, {"positions": []}, {"positions": [True]}, {"positions": [0] * 102},
                     range_args | ordered, range_args | {"step": 0}, {"start": 0, "end": 5},
                     {"start": -(10**308), "end": 10**308, "step": 1}):
            with self.subTest(args=args):
                reply = await self.call("invalid", tool=tool, target_document_id="a", arguments=joint | args)
                self.assertEqual(reply["code"], "invalid_arguments")
        self.assertTrue(self.dispatched.empty())
        for call_id, args in (("range", range_args), ("ordered", ordered)):
            args = joint | args
            reply = await self.call(call_id, tool=tool, target_document_id="a", arguments=args)
            self.assertEqual(reply["type"], "tool_received")
            self.assertEqual(await self.dispatched_call(tool, "a", args), call_id)
            self.adapter.finished(call_id, {"result": {}})
            self.assertEqual((await self.read())["type"], "tool_result")

    async def test_assembly_check_requires_target_and_nonempty_supported_check_list_or_null(self):
        tool = "check_assembly"
        for fields in ({}, {"target_document_id": " ", "arguments": {"checks": None}},
                       {"target_document_id": "a", "arguments": {}},
                       {"target_document_id": "a", "arguments": {"checks": []}},
                       {"target_document_id": "a", "arguments": {"checks": ["unapproved"]}},
                       {"target_document_id": "a", "arguments": {"checks": [{}]}},
                       {"target_document_id": "a", "arguments": {"checks": None, "offset": 0}}):
            with self.subTest(fields=fields):
                self.assertEqual((await self.call("d", tool=tool, **fields))["code"], "invalid_arguments")
        receipt = await self.call("d", tool=tool, target_document_id="a", arguments={"checks": None})
        self.assertEqual(receipt["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(tool, "a", {"checks": None}), "d")

    async def test_target_interference_requires_at_least_one_token_and_retired_names_are_unknown(self):
        for tool in ("check_duplicate_placements", "check_interference"):
            self.assertEqual((await self.call("x", tool=tool, target_document_id="a"))["code"], "unknown_tool")
        tool = "check_target_interference"
        for args in ({}, {"tokens": []}, {"tokens": [""]}, {"tokens": "one"}):
            self.assertEqual((await self.call("x", tool=tool, target_document_id="a", arguments=args))["code"],
                             "invalid_arguments")
        self.assertEqual((await self.call("x", tool=tool, target_document_id="a",
                                         arguments={"tokens": ["slot"]}))["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(tool, "a", {"tokens": ["slot"]}), "x")

    async def test_physical_properties_requires_open_document_and_optional_exact_token(self):
        tool = "get_physical_properties"
        fields = {"tool": tool, "target_document_id": "assembly", "arguments": {}}
        for bad in ({"target_document_id": None}, {"target_document_id": " "},
                    {"arguments": {"file_id": "saved"}}, {"arguments": {"entity_token": ""}},
                    {"arguments": {"entity_token": None}}, {"arguments": []},
                    {"arguments": {"entity_token": "nested", "extra": True}}):
            with self.subTest(bad=bad):
                self.assertEqual((await self.call("invalid", **(fields | bad)))["code"], "invalid_arguments")
        for call_id, arguments in (("design", {}), ("occurrence", {"entity_token": "nested"})):
            receipt = await self.call(call_id, **(fields | {"arguments": arguments}))
            self.assertEqual(receipt["type"], "tool_received")
            self.assertEqual(await self.dispatched_call(tool, "assembly", arguments), call_id)
            self.adapter.finished(call_id, {"result": {"document_name": "Assembly"}})
            reply = await self.read()
            self.assertEqual(await self.call(call_id, "get_tool_status"), reply)

    async def test_component_suppression_requires_one_ref_state_and_open_target(self):
        tool = "set_component_suppression"
        args = {"suppression_id": "a" * 32, "suppressed": False}
        for invalid in ({}, {"suppression_id": "a"}, args | {"entity_token": "instance"},
                        args | {"suppressed": 0}, args | {"suppression_id": " "}, args | {"suppression_id": "oops"}):
            self.assertEqual((await self.call("suppression", tool=tool, target_document_id="doc",
                                             arguments=invalid))["code"], "invalid_arguments")
        self.assertEqual((await self.call("suppression", tool=tool, arguments=args))["code"], "invalid_arguments")
        self.assertTrue(self.dispatched.empty())
        fields = {"tool": tool, "target_document_id": "doc", "arguments": args}
        reply = await self.call("suppression", **fields)
        self.assertEqual(reply["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(tool, "doc", args), "suppression")
        self.assertEqual(await self.call("suppression", **fields), reply)
        self.assertEqual((await self.call("suppression", **(fields | {"arguments": args | {"suppressed": True}})))["code"],
                         "call_id_conflict")

    async def test_component_links_use_a_valid_filter_offset_and_exact_target(self):
        tool = "list_component_links"
        for arguments in ({}, {"filter": "issues", "offset": 0}, {"filter": "all", "offset": -1},
                          {"filter": "all", "offset": True}, {"filter": "all", "offset": 2**53}):
            self.assertEqual((await self.call("bad", tool=tool, target_document_id="a",
                                             arguments=arguments))["code"], "invalid_arguments")
        arguments = {"filter": "attention", "offset": 0}
        self.assertEqual((await self.call("bad", tool=tool, arguments=arguments))["code"], "invalid_arguments")
        for arguments in (arguments, {"filter": "all", "offset": 7}):
            call = f'links-{arguments["filter"]}'
            receipt = await self.call(call, tool=tool, target_document_id="a", arguments=arguments)
            self.assertEqual(receipt["type"], "tool_received")
            self.assertEqual(await self.dispatched_call(tool, "a", arguments), call)
            self.adapter.finished(call, {"result": {"entries": []}})
            await self.read()

    async def test_save_requires_target_and_replays_only_its_original_outcome(self):
        fields = {"tool": "save_design", "target_document_id": "a"}
        for change in ({"target_document_id": ""}, {"target_document_id": None},
                       {"arguments": None}, {"arguments": {"file_id": "x"}}):
            self.assertEqual((await self.call("save", **(fields | change)))["code"], "invalid_arguments")
        receipt = await self.call("save", **fields)
        self.assertEqual(receipt["type"], "tool_received")
        self.assertEqual(await self.dispatched_call("save_design", "a"), "save")
        self.assertEqual(await self.call("save", **fields), receipt)
        self.assertEqual((await self.call("save", **(fields | {"target_document_id": "b"})))["code"], "call_id_conflict")
        self.adapter.finished("save", {"result": {"status": "saved", "document_id": "a",
                                                 "document_name": "A", "cloud_completion": "unverified"}})
        outcome = await self.read()
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("save", "get_tool_status"), outcome)
        self.assertEqual(await self.call("save", **fields), outcome)
        self.assertTrue(self.dispatched.empty())

    async def test_linked_insertion_dispatches_origin_and_offset_once(self):
        tool = "insert_linked_component"
        fields = {"tool": tool, "target_document_id": "assembly"}
        origin = {"source_version_id": "source-v2", "offset_mm": None}
        for args in ({}, origin | {"offset_mm": [1, 2]}, origin | {"offset_mm": [True, 0, 0]},
                     origin | {"source_version_id": ""}):
            self.assertEqual((await self.call("invalid", **fields, arguments=args))["code"], "invalid_arguments")
        self.assertEqual((await self.call("invalid", tool=tool, arguments=origin))["code"], "invalid_arguments")
        self.assertTrue(self.dispatched.empty())
        for call_id, offset in (("origin", None), ("offset", [12.5, -20, 5])):
            args = origin | {"offset_mm": offset}
            receipt = await self.call(call_id, **fields, arguments=args)
            self.assertEqual(receipt["type"], "tool_received")
            self.assertEqual(await self.dispatched_call(tool, "assembly", args), call_id)
            self.assertEqual(await self.call(call_id, **fields, arguments=args), receipt)
            self.adapter.finished(call_id, {"result": {"occurrence_path": "Source:1", "offset_mm": offset}})
            outcome = await self.read()
            await self.socket.close()
            await self.connect("reconnect")
            self.assertEqual(await self.call(call_id, "get_tool_status"), outcome)
            self.assertEqual(await self.call(call_id, **fields, arguments=args), outcome)
            self.assertTrue(self.dispatched.empty())

    async def test_component_link_update_accepts_preview_and_exact_update_id(self):
        tool = "update_component_link"
        fields = {"tool": tool, "target_document_id": "assembly"}
        args = {"entity_token": "placed", "expected_update_id": None}
        for invalid in ({}, args | {"expected_update_id": True}, args | {"expected_update_id": "unexpected"}):
            self.assertEqual((await self.call("bad", **fields, arguments=invalid))["code"], "invalid_arguments")
        self.assertEqual((await self.call("bad", tool=tool, arguments=args))["code"], "invalid_arguments")
        for call_id, expected in (("preview", None), ("apply", "a" * 64)):
            supplied = args | {"expected_update_id": expected}
            receipt = await self.call(call_id, **fields, arguments=supplied)
            self.assertEqual(receipt["type"], "tool_received")
            self.assertEqual(await self.dispatched_call(tool, "assembly", supplied), call_id)
            self.adapter.finished(call_id, {"result": {}})
            outcome = await self.read()
            self.assertEqual(await self.call(call_id, **fields, arguments=supplied), outcome)
        self.assertTrue(self.dispatched.empty())

    async def test_parameter_decision_is_bound_to_the_original_run_and_replayed(self):
        fields = {"tool": "set_parameter", "arguments": {"name": "width", "expected_expression": "8 mm",
                                                         "expression": "4 mm"}, "target_document_id": "doc"}
        for bad in ({"arguments": {}}, {"target_document_id": None}):
            self.assertEqual((await self.call("edit", **(fields | bad)))["code"], "invalid_arguments")
        receipt = await self.call("edit", **fields)
        self.assertEqual(receipt["type"], "tool_received")
        await self.dispatched_call("set_parameter", "doc", fields["arguments"])
        self.adapter.finished("edit", {"result": {"status": "warning_pending"}})
        pending = await self.read()
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("edit", "get_tool_status"), pending)
        self.assertEqual(await self.call("edit", **fields), pending)
        async def decide(action, **extra):
            return await self.call("edit", "resolve_parameter_warning", decision=action, **extra)
        self.assertEqual((await decide("keep", run_id="other"))["code"], "call_id_conflict")
        self.assertEqual((await decide("unknown"))["code"], "invalid_arguments")
        wake = self.adapter.wake_fusion
        def unavailable(*_):
            raise RuntimeError("test signal failure")
        self.adapter.wake_fusion = unavailable
        with self.assertLogs(Adapter.__module__, level="ERROR"):
            self.assertEqual((await decide("restore"))["type"], "tool_received")
            retry = await self.read()
        self.assertEqual(retry["result"]["status"], "warning_pending")
        self.assertEqual(retry["result"]["reason"], "fusion_event_unavailable")
        self.adapter.wake_fusion = wake
        ack = await decide("cancel")
        self.assertEqual(ack["type"], "tool_received")
        await self.dispatched_call("resolve_parameter_warning", "doc", {"decision": "cancel"})
        self.assertEqual(await decide("cancel"), ack)
        self.assertEqual((await decide("keep"))["code"], "decision_conflict")
        self.adapter.finished("edit", {"result": {"status": "restored"}})
        final = await self.read()
        self.assertEqual(await decide("cancel"), final)
        self.assertEqual(await self.call("edit", **fields), final)
        self.assertTrue(self.dispatched.empty())

    async def test_receipt_fifo_and_duplicates(self):
        receipt = await self.call("one")
        self.assertEqual(receipt["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(), "one")
        self.assertEqual(await self.call("one"), receipt)
        self.assertEqual((await self.call("two"))["type"], "tool_received")
        self.assertTrue(self.dispatched.empty())
        self.adapter.finished("one", {"result": {"name": "A"}})
        result = await self.read()
        self.assertEqual(result["result"], {"name": "A"})
        self.assertEqual(await self.dispatched_call(), "two")
        self.assertEqual(await self.call("one"), result)
        self.adapter.finished("two", {"result": {"name": None}})
        self.assertIsNone((await self.read())["result"]["name"])
        self.assertTrue(self.dispatched.empty())

    async def test_selection_activation_is_deduplicated_across_retries_and_reconnect(self):
        tool, target, args = "select_entities", "a", {"tokens": ["face"], "append": True}
        fields = {"tool": tool, "target_document_id": target, "arguments": args, "allow_activation": True}
        self.assertEqual((await self.call("selection", **fields))["type"], "tool_received")
        await self.dispatched_call(tool, target, args | {"activate_target": False})
        self.adapter.finished("selection", {"error": "activation_required", "activation_reason": "target_inactive"})
        pause = await self.read()
        self.assertEqual(pause["activation_attempt"], 1)
        self.assertEqual(await self.call("selection", **fields), pause)
        self.assertTrue(self.dispatched.empty())

        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("selection", "get_tool_status"), pause)
        for invalid in (False, 0, 2):
            response = await self.call("selection", "resume_tool", activation_attempt=invalid)
            self.assertEqual(response["code"], "call_not_waiting_for_activation")
        receipt = await self.call("selection", "resume_tool", activation_attempt=1)
        self.assertEqual(receipt["type"], "tool_received")
        await self.dispatched_call(tool, target, args | {"activate_target": True})
        self.assertEqual(await self.call("selection", "resume_tool", activation_attempt=1), receipt)
        self.assertTrue(self.dispatched.empty())

        self.adapter.finished("selection", {"error": "activation_required", "activation_reason": "activation_failed"})
        retry = await self.read()
        self.assertEqual(retry["activation_attempt"], 2)
        self.assertEqual(await self.call("selection", "resume_tool", activation_attempt=1), retry)
        self.assertTrue(self.dispatched.empty())
        self.assertEqual((await self.call("selection", "resume_tool", activation_attempt=2))["type"], "tool_received")
        await self.dispatched_call(tool, target, args | {"activate_target": True})
        self.adapter.finished("selection", {"error": "document_closed"})
        closed = await self.read()
        self.assertEqual(closed["error"], "document_closed")
        self.assertEqual(await self.call("selection", "resume_tool", activation_attempt=2), closed)
        self.assertTrue(self.dispatched.empty())

    async def test_list_queued_and_replayed_across_reconnect(self):
        tool = "list_open_documents"
        for fields in ({"arguments": {"extra": 1}}, {"target_document_id": "a"}):
            self.assertEqual((await self.call("two", tool=tool, **fields))["code"], "invalid_arguments")
        await self.call("one")
        await self.dispatched_call()
        receipt = await self.call("two", tool=tool)
        self.assertEqual(await self.call("two", tool=tool), receipt)
        self.assertEqual((await self.call("two"))["code"], "call_id_conflict")
        self.assertTrue(self.dispatched.empty())
        self.adapter.finished("one", {"result": {"name": "Old"}})
        await self.read()
        self.assertEqual(await self.dispatched_call(tool), "two")
        await self.socket.close()
        await self.connect("reconnect")
        self.adapter.finished("two", {"result": self.empty})
        result = await self.read()
        self.assertEqual(result["result"], self.empty)
        self.adapter.documents_changed({"documents": [{"id": "b", "name": "New"}], "active_document_id": "b"})
        await self.read()
        self.assertEqual(await self.call("two", "get_tool_status"), result)
        self.assertEqual(await self.call("two", tool=tool), result)
        self.assertTrue(self.dispatched.empty())
        await self.call("three", tool=tool)
        self.assertEqual(await self.dispatched_call(tool), "three")

    async def test_active_command_metadata_survives_disconnect_and_duplicate_requests(self):
        fields = {"tool": "replace_component", "target_document_id": "a",
                  "arguments": {"entity_token": "placed", "replacement_version_id": "pulley-v2"}}
        self.assertEqual((await self.call("replace", **fields))["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(fields["tool"], "a", fields["arguments"]), "replace")
        await self.socket.close()
        self.adapter.finished("replace", {"error": "Replacement did not start: finish Fusion command Extrude",
                                          "code": "fusion_command_active", "command_id": "Extrude"})
        await self.connect("reconnect")
        result = await self.call("replace", "get_tool_status")
        self.assertEqual(result, {"v": 1, "run_id": "run", "tool_call_id": "replace", "type": "tool_result",
                                  "error": "Replacement did not start: finish Fusion command Extrude",
                                  "code": "fusion_command_active", "command_id": "Extrude"})
        self.assertEqual(await self.call("replace", **fields), result)
        self.assertTrue(self.dispatched.empty())

    async def test_summary_reconnect_replays_only_the_original_target(self):
        tool = "get_design_summary"
        for target in (None, "", "  ", 1, []):
            self.assertEqual((await self.call("one", tool=tool, target_document_id=target))["code"], "invalid_arguments")
        args = {"tool": tool, "target_document_id": "a"}
        receipt = await self.call("one", **args)
        self.assertEqual(await self.dispatched_call(tool, "a"), "one")
        self.assertEqual(await self.call("one", **args), receipt)
        self.assertEqual((await self.call("one", tool=tool, target_document_id="b"))["code"], "call_id_conflict")
        self.adapter.finished("one", {"error": "document_closed"})
        result = await self.read()
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("one", "get_tool_status"), result)
        self.assertEqual(await self.call("one", **args), result)
        self.assertTrue(self.dispatched.empty())

    async def test_loss_after_receipt(self):
        receipt = await self.call("one")
        self.assertEqual(await self.dispatched_call(), "one")
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("one", "get_tool_status"), receipt)
        self.adapter.finished("one", {"result": {"name": "B"}})
        result = await self.read()
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("one", "get_tool_status"), result)
        self.assertTrue(self.dispatched.empty())

    async def test_backend_restart_waits_for_accepted_work(self):
        await self.call("one")
        self.assertEqual(await self.dispatched_call(), "one")
        await self.socket.close()
        await self.connect("reconnect", reject=True)
        # A still-pending call keeps the old identity alive.
        self.socket = await asyncio.wait_for(self.connections.get(), 5)
        self.assertEqual((await self.read())["type"], "reconnect")
        self.adapter.finished("one", {"result": {"name": None}})
        await self.send("error", code="unknown_session")
        await self.connect("register")
        self.assertEqual((await self.call("one", "get_tool_status"))["status"], "unknown")

    async def test_invalid_requests_and_protocol_version(self):
        self.assertEqual((await self.call("one", tool="other"))["code"], "unknown_tool")
        self.assertEqual((await self.call("one", target_document_id="x"))["code"], "invalid_arguments")
        self.assertEqual((await self.call("one", "resume_tool"))["code"], "call_not_waiting_for_activation")
        self.assertTrue(self.dispatched.empty())
        await self.call("one")
        self.assertEqual((await self.call("one", run_id="other"))["code"], "call_id_conflict")
        await self.socket.send('{"v":2,"type":"execute_tool"}')
        await asyncio.wait_for(self.socket.wait_closed(), 3)
        self.assertEqual(self.socket.close_code, 1002)

    async def test_document_change_and_close(self):
        snapshot = {"documents": [{"id": "a", "name": "A"}], "active_document_id": "a"}
        self.adapter.documents_changed(snapshot)
        self.assertEqual((await self.read())["active_document_id"], "a")
        self.adapter.documents_changed(snapshot)
        self.adapter.documents_changed(self.empty)
        self.assertEqual((await self.read())["documents"], [])

    async def test_inspection_replay_requires_same_entity_and_document(self):
        fields = {"tool": "inspect_entity", "arguments": {"entity_token": "face"}, "target_document_id": "a"}
        for invalid in ({"arguments": {}}, {"arguments": {"entity_token": ""}}, {"target_document_id": None}):
            self.assertEqual((await self.call("one", **(fields | invalid)))["code"], "invalid_arguments")
        self.assertTrue(self.dispatched.empty())

        receipt = await self.call("one", **fields)
        self.assertEqual(await self.dispatched_call("inspect_entity", "a", fields["arguments"]), "one")
        self.assertEqual(await self.call("one", **fields), receipt)
        for change in ({"arguments": {"entity_token": "edge"}}, {"target_document_id": "b"}):
            self.assertEqual((await self.call("one", **(fields | change)))["code"], "call_id_conflict")
        self.adapter.finished("one", {"error": "entity_stale"})
        outcome = await self.read()
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("one", "get_tool_status"), outcome)
        self.assertTrue(self.dispatched.empty())

    async def test_open_saved_design_is_session_scoped_and_replayed_without_reopening(self):
        fields = {"tool": "open_saved_design", "arguments": {"file_id": "saved"}}
        for change in ({"target_document_id": "parent"}, {"arguments": {}}, {"arguments": {"file_id": " "}}):
            self.assertEqual((await self.call("one", **(fields | change)))["code"], "invalid_arguments")
        self.assertEqual((await self.call("one", **fields))["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(fields["tool"], None, fields["arguments"]), "one")
        self.adapter.finished("one", {"result": {"status": "opened"}})
        reply = await self.read()
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("one", "get_tool_status"), reply)
        self.assertEqual(await self.call("one", **fields), reply)
        self.assertTrue(self.dispatched.empty())

    async def test_saved_inspection_routes_one_file_and_replays_its_outcome(self):
        args = {"file_id": "lineage", "entity_token": "face"}
        fields = {"tool": "inspect_entity", "arguments": args}
        for invalid in ({"target_document_id": "a"}, {"arguments": args | {"file_id": ""}},
                        {"tool": "measure_distance", "arguments": {"first_token": "a", "second_token": "b", **args}}):
            self.assertEqual((await self.call("saved", **(fields | invalid)))["code"], "invalid_arguments")
        self.assertEqual((await self.call("saved", **fields))["type"], "tool_received")
        self.assertEqual(await self.dispatched_call("inspect_entity", None, args), "saved")
        self.assertEqual((await self.call("saved", **(fields | {"arguments": args | {"file_id": "other"}})))["code"],
                         "call_id_conflict")
        self.adapter.finished("saved", {"error": "entity_stale"})
        result = await self.read()
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("saved", **fields), result)
        self.assertTrue(self.dispatched.empty())

    async def test_configuration_lookup_requires_saved_scope_and_typed_arguments(self):
        tool = "list_design_configurations"
        args = {"file_id": "lineage", "offset": 0, "expected_version_id": None}
        fields = {"tool": tool, "arguments": args}
        for bad in ({"target_document_id": "a"}, {"arguments": args | {"offset": True}},
                    {"arguments": args | {"file_id": ""}}, {"arguments": args | {"offset": 2**53}},
                    {"arguments": args | {"expected_version_id": "v1"}}, {"arguments": args | {"offset": 1}},
                    {"arguments": {"file_id": "lineage"}}):
            self.assertEqual((await self.call("config", **(fields | bad)))["code"], "invalid_arguments")
        continuation = args | {"offset": 1, "expected_version_id": "v1"}
        self.assertEqual((await self.call("config", tool=tool, arguments=continuation))["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(tool, None, continuation), "config")

    async def test_measurement_replay_preserves_input_order(self):
        args = {"first_token": "face:1", "second_token": "face:2"}
        reverse = {"first_token": "face:2", "second_token": "face:1"}
        for tool in ("measure_distance", "measure_angle"):
            with self.subTest(tool=tool):
                fields = {"tool": tool, "target_document_id": "a", "arguments": args}
                for invalid in ({"arguments": {"first_token": "x"}}, {"arguments": args | {"second_token": ""}},
                                {"target_document_id": None}):
                    self.assertEqual((await self.call(tool, **(fields | invalid)))["code"], "invalid_arguments")
                await self.call(tool, **fields)
                self.assertEqual(await self.dispatched_call(tool, "a", args), tool)
                self.assertEqual((await self.call(tool, **(fields | {"arguments": reverse})))["code"], "call_id_conflict")
                self.adapter.finished(tool, {"error": "measurement_unavailable"})
                outcome = await self.read()
                self.assertEqual(await self.call(tool, **fields), outcome)
                self.assertTrue(self.dispatched.empty())
