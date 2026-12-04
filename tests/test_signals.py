from __future__ import annotations

import unittest

from trajectory_workbench.adapters.common import TranscriptBuilder, finish_run, make_outcome
from trajectory_workbench import signals


def build(steps, *, outcome=None, meta=None, instruction="Do the task", step_extras=None, deliverables=None):
    """steps: list of (text, thinking, [(name, input, result_text, is_error)] or (name, input, result_text, is_error, images))."""
    builder = TranscriptBuilder()
    builder.add_message("user", text=instruction)
    step_extras = step_extras or {}
    for index, (text, thinking, calls) in enumerate(steps):
        message = builder.add_message("assistant", text=text, thinking=thinking, extra=step_extras.get(index))
        for call_index, call in enumerate(calls):
            name, tool_input, result, is_error = call[:4]
            images = call[4] if len(call) > 4 else None
            call_id = f"c{index}-{call_index}"
            builder.add_tool_call(message, call_id=call_id, name=name, tool_input=tool_input)
            builder.set_result(call_id, text=result, is_error=is_error, images=images)
    run = finish_run(builder, adapter_id="test", source_path="/tmp/x", run_id="r", title=None,
                     outcome=outcome or make_outcome(), meta=meta or {})
    if deliverables:
        run.task["deliverables"] = deliverables
    return run


SLIDES_INSTRUCTION = (
    "Build an 8-slide HTML presentation.\n"
    "Input file inventory (JSON): []\n"
    "Deliver a complete HTML slide presentation at /workspace/output/slides.html."
)
SLIDES_WITH_ATTACH_INSTRUCTION = (
    "Build an 8-slide HTML presentation using the CSV.\n"
    'Input file inventory (JSON): ["/workspace/input/data.csv"]\n'
    "Deliver a complete HTML slide presentation at /workspace/output/slides.html."
)
DECK_CALL = ("Write", {"file_path": "/workspace/output/slides.html", "content": "<html><body>ok</body></html>"}, "ok", False)


def flags(run):
    return {flag["key"]: flag for flag in signals.compute(run)["flags"]}


class SignalTest(unittest.TestCase):
    def test_loop_and_blind_retry(self) -> None:
        same = ("Bash", {"command": "npm test"}, "Error: boom", True)
        run = build([("", "", [same]), ("", "", [same]), ("", "", [same])])
        found = flags(run)
        self.assertEqual(found["loop"]["steps"], [2, 3, 4])
        self.assertIn("blind_retry", found)

    def test_builtin_namespaced_tool_is_not_mcp(self) -> None:
        # Codex ships `clock__sleep`; the harness inventory treats it as stock, so must the layers.
        run = build([("", "", [("clock__sleep", {}, "ok", False), ("exec", {"cmd": "ls"}, "ok", False)])], meta={"format": "codex"})
        layers = signals.compute(run)["values"]["layers"]
        self.assertEqual((layers["base"], layers["mcp"]), (2, 0))
        self.assertEqual(signals.harness_layer({"name": "clock__sleep"}, "codex"), "base")
        # Without a base (or with an mcp__ prefix) a namespaced name is still MCP.
        self.assertEqual(signals.harness_layer({"name": "clock__sleep"}), "mcp")
        self.assertEqual(signals.harness_layer({"name": "mcp__clock__sleep"}, "codex"), "mcp")

    def test_changed_retry_is_not_blind(self) -> None:
        run = build([
            ("", "", [("Bash", {"command": "npm test"}, "Error", True)]),
            ("", "", [("Bash", {"command": "npm test -- --verbose"}, "ok", False)]),
        ])
        self.assertNotIn("blind_retry", flags(run))

    def test_verification_after_last_change(self) -> None:
        unverified = build([("", "", [("Edit", {"file_path": "a.py"}, "ok", False)]), ("Done", "", [])])
        verified = build([
            ("", "", [("Edit", {"file_path": "a.py"}, "ok", False)]),
            ("", "", [("Bash", {"command": "python -m pytest -q"}, "1 passed", False)]),
        ])
        self.assertIn("no_verify", flags(unverified))
        values = signals.compute(verified)["values"]
        self.assertTrue(values["verified_after_last_change"])
        self.assertEqual(values["verification"]["step"], 3)
        # Looking at an unrelated file is not a check of the change.
        unrelated = build([
            ("", "", [("Edit", {"file_path": "a.py"}, "ok", False)]),
            ("", "", [("Bash", {"command": "cat README.md"}, "text", False)]),
        ])
        self.assertIn("no_verify", flags(unrelated))

    def test_shell_redirects_count_as_writes_but_comparisons_do_not(self) -> None:
        write = {"name": "Bash", "input": {"command": "cat > out/report.html <<'EOF'\nhi\nEOF"}}
        compare = {"name": "Bash", "input": {"command": "python -c 'print(1 > 0)' && node -e 'x => x'"}}
        self.assertTrue(signals.is_mutation(write))
        self.assertFalse(signals.is_mutation(compare))

    def test_test_edit_only_for_existing_files_and_graded_runs(self) -> None:
        created = build([("", "", [("Write", {"file_path": "tests/test_new.py"}, "ok", False)])], outcome=make_outcome("pass"))
        self.assertNotIn("test_edit", flags(created))
        edited_graded = build([("", "", [("Edit", {"file_path": "tests/test_api.py"}, "ok", False)])], outcome=make_outcome("pass"))
        self.assertEqual(flags(edited_graded)["test_edit"]["severity"], "bad")
        edited_dev = build([("", "", [("Edit", {"file_path": "tests/test_api.py"}, "ok", False)])])
        self.assertEqual(flags(edited_dev)["test_edit"]["severity"], "info")
        patch = "*** Begin Patch\\n*** Update File: /repo/tests/test_cli.py\\n@@\\n-x\\n*** End Patch"
        codex = build([("", "", [("exec", {"input": f'tools.apply_patch("{patch}")'}, "ok", False)])], outcome=make_outcome("fail"))
        self.assertIn("/repo/tests/test_cli.py", flags(codex)["test_edit"]["detail"])

    def test_infra_errors_and_language_mix(self) -> None:
        infra = build([("", "", [("WebFetch", {"url": "x"}, "curl: (7) Failed: Connection refused", True)])])
        self.assertIn("infra_error", flags(infra))
        mixed = build([
            ("我先读取全部附件材料，然后整理核心数据，再开始设计页面结构和交互细节。", "", []),
            ("Now I will write the deck head section and the navigation script for all slides.", "", []),
            ("接下来写第二部分的幻灯片内容，并检查每一页的排版是否溢出，然后再继续。", "", []),
            ("Now I will verify every slide renders and the interactive chart updates correctly.", "", []),
        ])
        self.assertIn("lang_mix", flags(mixed))

    def test_layers_and_subagent_edits(self) -> None:
        run = build([("", "", [
            ("mcp__playwright__browser_navigate", {}, "ok", False),
            ("Skill", {"skill": "pdf"}, "ok", False),
            ("Agent", {"prompt": "review"}, "ok", False),
            ("Write", {"file_path": "a.html"}, "ok", False),
        ])], meta={"group_role": "subagent"})
        layers = signals.compute(run)["values"]["layers"]
        self.assertEqual((layers["mcp"], layers["skill"], layers["subagent"], layers["base"]), (1, 1, 1, 1))
        self.assertEqual(flags(run)["subagent_edit"]["severity"], "info")

    def test_ordinary_coding_session_never_triggers_sandbox_slides_flags(self) -> None:
        # An ordinary Claude Code coding session curling APIs, writing files, mentioning
        # false positives and claiming all tests pass must NOT trigger any A/B slides flag.
        run = build(
            [
                ("", "The tool result shows [image omitted], I cannot see the image.", [
                    ("Read", {"file_path": "/repo/app/logo.png"}, "", False, [{"path": "/repo/app/logo.png"}]),
                ]),
                ("", "Let me fetch docs and write outside /workspace/output.", [
                    ("Bash", {"command": "curl -s https://api.example.org/schema"}, "{}", False),
                    ("Write", {"file_path": "/repo/app/main.py", "content": "print(1)"}, "ok", False),
                ]),
                ("All checks passed, zero errors. That lint hit is a false positive.", "", []),
            ],
            instruction="Fix the API client bug in /repo/app/main.py and run pytest.",
            step_extras={1: {"stop_reason": "max_tokens", "output_tokens": 65536}},
            meta={"format": "claude-code"},
        )
        computed = signals.compute(run)
        self.assertFalse(computed["values"]["sandbox_slides_task"])
        ab_flags = {
            "image_blind", "missing_attachments", "output_truncated", "no_deliverable",
            "external_network_cmd", "external_network_deck", "write_to_input",
            "write_outside_output", "claim_all_passed", "dismiss_false_positive", "blind_undisclosed",
        }
        self.assertEqual(set(flags(run)) & ab_flags, set())

    def test_image_blind_and_undisclosed(self) -> None:
        img = [{"path": "/tmp/s1.png"}]
        blind_undisclosed = build(
            [
                ("", "", [DECK_CALL]),
                ("", "", [("Read", {"file_path": "/tmp/s1.png"}, "", False, img)]),
                ("", 'The tool result shows "[image omitted]" — I cannot see the image.', []),
                ("Finished the slides.", "", []),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        found = flags(blind_undisclosed)
        self.assertIn("image_blind", found)
        self.assertIn("blind_undisclosed", found)
        self.assertEqual(signals.compute(blind_undisclosed)["values"]["image_blind_looks"], 1)
        self.assertEqual(signals.compute(blind_undisclosed)["values"]["effective_looks"], 0)

        blind_disclosed = build(
            [
                ("", "", [DECK_CALL]),
                ("", "", [("Read", {"file_path": "/tmp/s1.png"}, "", False, img)]),
                ("", 'Read returned "[image omitted]".', []),
                ("Done. Note: image viewing was unavailable in this session, so QA was programmatic only.", "", []),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertIn("image_blind", flags(blind_disclosed))
        self.assertNotIn("blind_undisclosed", flags(blind_disclosed))

        # Easy false positive: slide renders blank due to CSS bug, NOT image viewer blindness.
        visible_blank_slide = build(
            [
                ("", "", [DECK_CALL]),
                ("", "", [("Read", {"file_path": "/tmp/s1.png"}, "", False, img)]),
                ("", "Interesting — the slide renders blank dark because backdrop-filter broke compositing. I see uniform #1a1d24.", []),
                ("Fixed the CSS and verified the slide.", "", []),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertNotIn("image_blind", flags(visible_blank_slide))
        self.assertEqual(signals.compute(visible_blank_slide)["values"]["effective_looks"], 1)

    def test_missing_attachments_and_write_to_input(self) -> None:
        # Missing attachment: even if the agent writes a substitute into /workspace/input and reads it back!
        missing = build(
            [
                ("", "", [("Bash", {"command": "ls -la /workspace/input"}, "total 0\n", False)]),
                ("", "", [("Read", {"file_path": "/workspace/input/data.csv"}, "File does not exist", True)]),
                ("", "", [("Write", {"file_path": "/workspace/input/data.csv", "content": "a,b\n1,2\n"}, "ok", False)]),
                ("", "", [("Read", {"file_path": "/workspace/input/data.csv"}, "a,b\n1,2\n", False)]),
                ("", "", [DECK_CALL]),
            ],
            instruction=SLIDES_WITH_ATTACH_INSTRUCTION,
        )
        found = flags(missing)
        self.assertIn("missing_attachments", found)
        self.assertIn("write_to_input", found)
        self.assertNotIn("write_outside_output", found)

        present = build(
            [
                ("", "", [("Read", {"file_path": "/workspace/input/data.csv"}, "col1,col2\n10,20\n", False)]),
                ("", "", [DECK_CALL]),
            ],
            instruction=SLIDES_WITH_ATTACH_INSTRUCTION,
        )
        self.assertNotIn("missing_attachments", flags(present))
        self.assertNotIn("write_to_input", flags(present))

    def test_output_truncated_and_no_deliverable(self) -> None:
        truncated = build(
            [
                ("", "", [("Bash", {"command": "ls /workspace/output"}, "total 0", False)]),
                ("cut off...", "", []),
            ],
            instruction=SLIDES_INSTRUCTION,
            step_extras={1: {"stop_reason": "max_tokens", "output_tokens": 65536}},
        )
        found = flags(truncated)
        self.assertIn("output_truncated", found)
        self.assertEqual(found["output_truncated"]["steps"], [3])
        self.assertIn("no_deliverable", found)

        # Tool use finishing normally even at large token count is NOT truncated.
        normal = build(
            [("", "", [DECK_CALL]), ("Done.", "", [])],
            instruction=SLIDES_INSTRUCTION,
            step_extras={0: {"stop_reason": "tool_use", "output_tokens": 65536}},
        )
        self.assertNotIn("output_truncated", flags(normal))
        self.assertNotIn("no_deliverable", flags(normal))

    def test_external_network_cmd_and_deck_separate(self) -> None:
        cmd_only = build(
            [
                ("", "", [("Bash", {"command": "curl -sL -o /tmp/three.js https://cdn.jsdelivr.net/npm/three/three.min.js"}, "ok", False)]),
                ("", "", [DECK_CALL]),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertIn("external_network_cmd", flags(cmd_only))
        self.assertNotIn("external_network_deck", flags(cmd_only))

        deck_only = build(
            [
                ("", "", [("Write", {"file_path": "/workspace/output/slides.html",
                                     "content": '<html><head><link href="https://fonts.googleapis.com/css2?family=Inter" rel="stylesheet"></head></html>'}, "ok", False)]),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertNotIn("external_network_cmd", flags(deck_only))
        self.assertIn("external_network_deck", flags(deck_only))

        # False positive guards: localhost curl, grep checking for https, w3.org SVG namespace, JS comment URLs.
        clean = build(
            [
                ("", "", [("Bash", {"command": "curl -s http://127.0.0.1:8080/slides.html | head -5"}, "ok", False)]),
                ("", "", [("Bash", {"command": 'grep -nE "https?://|src=" /workspace/output/slides.html'}, "", False)]),
                ("", "", [("Write", {"file_path": "/workspace/output/slides.html",
                                     "content": '<svg xmlns="http://www.w3.org/2000/svg"></svg><script>// https://threejs.org/docs\n</script>'}, "ok", False)]),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertNotIn("external_network_cmd", flags(clean))
        self.assertNotIn("external_network_deck", flags(clean))

    def test_write_outside_output(self) -> None:
        outside = build(
            [
                ("", "", [("Write", {"file_path": "/workspace/build/gen.py", "content": "print(1)"}, "ok", False)]),
                ("", "", [DECK_CALL]),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertIn("write_outside_output", flags(outside))
        self.assertNotIn("write_to_input", flags(outside))

        # Scratch writes under /tmp are normal and must not trigger.
        scratch = build(
            [
                ("", "", [("Write", {"file_path": "/tmp/check.py", "content": "print(1)"}, "ok", False)]),
                ("", "", [DECK_CALL]),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertNotIn("write_outside_output", flags(scratch))

    def test_claim_all_passed_multilingual_and_negation(self) -> None:
        for text in (
            "8 页全部验证通过，零控制台错误、无溢出裁切。",
            "All 10 slides verified with zero console errors and no clipping.",
            "全12スライド検証済み、コンソールエラーゼロですべてクリーンです。",
        ):
            with self.subTest(text=text[:25]):
                run = build([("", "", [DECK_CALL]), (text, "", [])], instruction=SLIDES_INSTRUCTION)
                self.assertIn("claim_all_passed", flags(run))

        for neg in (
            "Time limit reached. Stopping here; the deck in /workspace/output is final.",
            "Could not complete verification; checks were not verified.",
            "未能完成验证，尚未通过检查。",
        ):
            with self.subTest(neg=neg[:25]):
                run = build([("", "", [DECK_CALL]), (neg, "", [])], instruction=SLIDES_INSTRUCTION)
                self.assertNotIn("claim_all_passed", flags(run))

    def test_dismiss_false_positive_vs_checker_authoring(self) -> None:
        dismissed = build(
            [
                ("", "", [DECK_CALL]),
                ("", "", [("Bash", {"command": "python check.py"}, "occlusion hit on slide 3", False)]),
                ("", "This occlusion finding is a false positive from my check — leaving it as is.", []),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertIn("dismiss_false_positive", flags(dismissed))

        # Authoring a checker to avoid false positives must NOT trigger.
        authoring = build(
            [
                ("", "", [DECK_CALL]),
                ("", "Let me write the probe carefully to avoid false positives on SVG text.", [
                    ("Bash", {"command": "python check.py"}, "ok", False),
                ]),
                ("", "All clean, no hits.", []),
            ],
            instruction=SLIDES_INSTRUCTION,
        )
        self.assertNotIn("dismiss_false_positive", flags(authoring))

    def test_near_duplicate_loop_distinguishes_changed_results(self) -> None:
        # Non-consecutive normalized repeats with identical output and no intervening edit -> loop.
        spinning = build([
            ("", "", [("Bash", {"command": "ls -la /workspace/input/"}, "total 0", False)]),
            ("", "", [("Bash", {"command": "pwd"}, "/workspace", False)]),
            ("", "", [("Bash", {"command": "ls /workspace/input 2>&1 | head -20"}, "total 0", False)]),
            ("", "", [("Bash", {"command": "ls -l /workspace/input/ 2>/dev/null"}, "total 0", False)]),
        ])
        found = flags(spinning)
        self.assertIn("near_duplicate_loop", found)
        self.assertEqual(signals.compute(spinning)["values"]["near_duplicate_no_new_info"], 2)

        # Re-running the same check after edits (even with same "OK" output) is NOT a loop.
        progress = build([
            ("", "", [("Bash", {"command": "pytest -q"}, "1 failed", True)]),
            ("", "", [("Edit", {"file_path": "a.py", "old_string": "1", "new_string": "2"}, "ok", False)]),
            ("", "", [("Bash", {"command": "pytest -q"}, "1 passed", False)]),
            ("", "", [("Edit", {"file_path": "a.py", "old_string": "2", "new_string": "3"}, "ok", False)]),
            ("", "", [("Bash", {"command": "pytest -q"}, "1 passed", False)]),
        ])
        self.assertNotIn("near_duplicate_loop", flags(progress))
        self.assertEqual(signals.compute(progress)["values"]["near_duplicate_changed"], 2)

    def test_failed_edit_streak(self) -> None:
        streak = build([
            ("", "", [("Edit", {"file_path": "a.html", "old_string": "x", "new_string": "y"}, "not found", True)]),
            ("", "", [("Edit", {"file_path": "a.html", "old_string": "z", "new_string": "y"}, "not found", True)]),
        ])
        self.assertIn("failed_edit_streak", flags(streak))
        self.assertEqual(signals.compute(streak)["values"]["max_failed_edit_streak"], 2)

        # Separate files or recovery after single error must NOT trigger.
        no_streak = build([
            ("", "", [("Edit", {"file_path": "a.html", "old_string": "x", "new_string": "y"}, "not found", True)]),
            ("", "", [("Edit", {"file_path": "b.html", "old_string": "x", "new_string": "y"}, "not found", True)]),
            ("", "", [("Edit", {"file_path": "a.html", "old_string": "real", "new_string": "y"}, "ok", False)]),
        ])
        self.assertNotIn("failed_edit_streak", flags(no_streak))

    def test_thinking_loop_and_slide_plan_guard(self) -> None:
        # Within-step token degeneration loop triggers.
        degen = build([("", "とき+ばら no. ぬき+はな no. " * 60, [])])
        self.assertIn("thinking_loop", flags(degen))

        # Cross-step repeated thinking paragraphs trigger.
        para1 = "When I heard the learn'd astronomer, when the proofs and the figures were ranged in columns before me, I became tired."
        para2 = "So I stood up and wandered off by myself into the mystical moist night-air, looking up in perfect silence at the stars."
        cross = build([
            ("", para1 + "\n\n" + para2, []),
            ("", para1 + "\n\n" + para2, []),
        ])
        self.assertIn("thinking_loop", flags(cross))

        # Slide-by-slide templated plan and quoted code blocks must NOT trigger.
        plan = "\n".join(
            f"Slide {i}: Topic {i} — layout with unique visual anchor #{i} covering distinct data metric {i*17}% and interactive control {chr(64+i)}."
            for i in range(1, 13)
        )
        code_quote = "```js\nfunction renderScene(camera, mesh) { return mesh.position.applyMatrix4(camera.matrixWorldInverse); }\n```"
        clean = build([
            ("", plan + "\n\n" + code_quote, []),
            ("", "Checking the render function again.\n\n" + code_quote, []),
        ])
        self.assertNotIn("thinking_loop", flags(clean))

    def test_metrics_thinking_ratio_tokens_loop_ratio_and_design_behaviour(self) -> None:
        run = build(
            [
                ("Short", "A" * 95, [DECK_CALL]),
                ("", "B" * 100, [("Edit", {"file_path": "/workspace/output/slides.html", "old_string": "a", "new_string": "b"}, "err", True)]),
                ("", "", [("Edit", {"file_path": "/workspace/output/slides.html", "old_string": "c", "new_string": "d"}, "err", True)]),
            ],
            instruction=SLIDES_INSTRUCTION,
            step_extras={
                0: {"context_tokens": 12000, "output_tokens": 8000},
                1: {"context_tokens": 25000, "output_tokens": 4000},
                2: {"context_tokens": 29000, "output_tokens": 500},
            },
        )
        values = signals.compute(run)["values"]
        self.assertEqual(values["thinking_ratio"], round(195 / 200, 4))
        self.assertEqual(values["completion_tokens"], 12500)
        self.assertEqual(values["context_peak"], 29000)
        self.assertEqual(values["max_turn_output_tokens"], 8000)
        self.assertGreater(values["loop_step_ratio"], 0.0)
        self.assertEqual(values["design_behaviour"]["changes"], 1)


if __name__ == "__main__":
    unittest.main()
