"""App delivery & Delivery setup: prerequisites live on the dedicated Delivery setup page (#/delivery/setup) alongside
build/distribution target settings. On App delivery (#/delivery), setup steps appear front and center when something is still
missing (hiding the empty send card), and stay out of the way once everything is set up."""
import unittest
from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text()
CSS = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "style.css").read_text()
HELPERS = APP[APP.index("function buildDeliveryTargetCard("):APP.index("pages.delivery = async")]
PAGE = APP[APP.index("pages.delivery = async"):APP.index('pages["delivery-setup"] = async')]
SETUP_PAGE = APP[APP.index('pages["delivery-setup"] = async'):APP.index("function kpiFormBody(")]


class ContainerMarkupTests(unittest.TestCase):
    def container(self) -> str:
        start = HELPERS.index('const prereqHtml = web ? ""')
        return HELPERS[start:HELPERS.index("</section>`;", start)]

    def test_it_holds_build_distribution_signing_and_the_server_and_a_place_for_what_is_done(self):
        html = self.container()
        for bit in ("${targetCardHtml}", 'id="prereq-signing"', 'id="signing-card"', 'id="prereq-server"', 'id="prereq-todo"',
                    'id="prereq-done"', 'id="prereq-done-list"', "Already set up (", "Build delivery"):
            self.assertIn(bit, html)
        self.assertIn('title: "Build distribution"', HELPERS)
        self.assertIn("settingsCardHtml(", HELPERS)

    def test_a_web_project_has_no_mobile_prereqs_on_delivery_or_setup(self):
        html = self.container()
        self.assertIn('const prereqHtml = web ? ""', HELPERS)
        self.assertIn('${setupPage ? "" : (targetReady ? " hidden" : "")}', html)
        self.assertIn('if (query?.get?.("setup") === "1" && canEditTarget)', PAGE)
        self.assertIn("openDeliverySetupDialog(d", PAGE)

    def test_delivery_page_hides_send_card_when_not_set_up_and_opens_setup_drawer(self):
        self.assertIn('id="delivery-send"${!web && !targetReady ? " hidden" : ""}', PAGE)
        self.assertIn('id="delivery-setup-btn"', PAGE)
        self.assertIn('id="web-setup-open-btn"', PAGE)
        self.assertIn("Set up previews", PAGE)
        self.assertNotIn("Advanced delivery settings", PAGE)
        html = PAGE[PAGE.index('html: `${prereqHtml}'):][:300]
        self.assertLess(html.index("${prereqHtml}"), html.index("${branchCard}"))
        self.assertLess(html.index("${branchCard}"), html.index('id="server-card"'))

    def test_setup_route_redirects_into_delivery_and_opens_contextual_setup_dialog(self):
        self.assertIn('params.set("setup", "1");', SETUP_PAGE)
        self.assertIn("return pages.delivery([], params);", SETUP_PAGE)
        self.assertIn("async function openDeliverySetupDialog(", HELPERS)
        self.assertIn("buildDeliveryTargetCard(", HELPERS)
        self.assertIn("syncDeliveryTargetFields(dlg);", HELPERS)
        self.assertIn("collectDeliveryTargetPayload(dlg);", HELPERS)
        self.assertNotIn("<form", HELPERS[HELPERS.index("function buildDeliveryTargetCard("):HELPERS.index("async function openDeliverySetupDialog(")])
        self.assertIn('href="#/config/firebase"', HELPERS)
        self.assertIn('if (parts[0] === "delivery" && parts[1] === "setup") return { page: "delivery-setup"', APP)
        self.assertIn('if (r.page === "delivery-setup") return "#/delivery";', APP)

    def test_delivery_field_visibility_and_payload_filtering_behavior(self):
        import subprocess
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const app = fs.readFileSync("orchestrator/web/static/app.js", "utf8");
const start = app.indexOf("function syncDeliveryTargetFields(");
const end = app.indexOf("function buildDeliveryTargetCard(");
const fnCode = app.slice(start, end);
const syncDeliveryTargetFields = new Function(fnCode + "\nreturn syncDeliveryTargetFields;")();
const collectDeliveryTargetPayload = new Function(fnCode + "\nreturn collectDeliveryTargetPayload;")();

const iosNote = { dataset: { for: "ios" }, hidden: false };
const webSite = { dataset: { for: "web" }, hidden: false };
const androidBlock = { dataset: { for: "android file" }, hidden: false };
const platInput = { name: "delivery_platform", value: "web", disabled: false, type: "select-one", closest: () => null };
const hostingInput = { name: "firebase_hosting_target", value: "my-site", disabled: false, type: "text", closest: () => webSite.hidden ? webSite : null };
const artifactInput = { name: "delivery_artifact", value: "app.apk", disabled: false, type: "text", closest: () => androidBlock.hidden ? androidBlock : null };
const autoInput = { name: "automatic", checked: true, disabled: false, type: "checkbox", closest: () => null };

const container = {
  querySelector: (sel) => sel === '[name="delivery_platform"]' ? platInput : null,
  querySelectorAll: (sel) => sel === "[data-for]" ? [iosNote, webSite, androidBlock] : [platInput, hostingInput, artifactInput, autoInput],
};
const root = { querySelector: (sel) => sel === "#delivery-target-fields" ? container : null };

syncDeliveryTargetFields(root);
assert.equal(webSite.hidden, false);
assert.equal(iosNote.hidden, true);
assert.equal(androidBlock.hidden, true);
assert.deepEqual(collectDeliveryTargetPayload(root), {
  delivery_platform: "web",
  firebase_hosting_target: "my-site",
  automatic: true,
});

platInput.value = "android";
syncDeliveryTargetFields(root);
assert.equal(webSite.hidden, true);
assert.equal(androidBlock.hidden, false);
assert.deepEqual(collectDeliveryTargetPayload(root), {
  delivery_platform: "android",
  delivery_artifact: "app.apk",
  automatic: true,
});
"""
        res = subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)

    def test_code_quality_unsupported_languages_has_action(self):
        self.assertIn('id="cq-supported-langs-btn"', APP)
        self.assertIn("View supported languages", APP)
        self.assertIn('id="cq-scan-details"', APP)


class StateTests(unittest.TestCase):
    def test_signing_reports_ready_todo_or_not_applicable(self):
        fn = APP[APP.index("async function loadSigningCard("):]
        fn = fn[:fn.index("\n}\n")]
        self.assertIn("onState = () => {}", fn)
        self.assertIn('item.state !== "no-project"', fn)
        self.assertIn('item.state !== "not-needed"', fn)
        self.assertIn("visibilitychange", fn)
        self.assertIn('["ready", "env", "unknown"].includes(item.state)', fn)  # "can't tell" isn't nagged about
        self.assertIn("onState(null)", fn)  # a failed load means it doesn't apply, not that it is missing

    def test_a_server_is_a_prerequisite_only_when_builds_start_it_first(self):
        fn = APP[APP.index("async function loadServerCard("):]
        fn = fn[:fn.index("\n}\n")]
        self.assertIn("required: (view.app || []).some((a) => a.id === picked.id && a.machine === view.machine)", fn)
        self.assertIn('picked.status?.state === "running"', fn)
        self.assertIn("onState(null)", fn)
        wiring = HELPERS[HELPERS.index("loadServerCard(serverCard"):][:450]
        self.assertIn("if (s?.required && items.server)", wiring)
        self.assertIn('report("server", null)', wiring)

    def test_the_container_sorts_items_and_hides_all_set_on_delivery_while_keeping_it_on_setup(self):
        wiring = HELPERS[HELPERS.index("const refreshPrereqs = () =>"):HELPERS.index("const report = ")]
        for bit in ('it.ready === false', 'it.ready === true', 'it.ready === null', '`${todo.length} to do` : "All set"',
                    'if (setupPage)', 'box.hidden = !todo.length', 'send.before(box)',
                    'const waiting = ["target", "signing"].some'):
            self.assertIn(bit, wiring)

    def test_the_slow_server_check_is_not_waited_for(self):
        wiring = HELPERS[HELPERS.index("const refreshPrereqs = () =>"):HELPERS.index("const report = ")]
        self.assertNotIn('"server"].some', wiring)


class StyleTests(unittest.TestCase):
    def test_cards_inside_the_container_do_not_add_their_own_spacing(self):
        self.assertIn(".prereqs .card { margin-bottom: 0; box-shadow: none; }", CSS)


class UnityIosPrereqTests(unittest.TestCase):
    def test_detects_missing_and_installed_unity_ios_support(self):
        import os
        import tempfile
        from unittest import mock
        from orchestrator import delivery_setup

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "DaocUnity" / "Assets").mkdir(parents=True)
            (root / "DaocUnity" / "ProjectSettings").mkdir(parents=True)
            (root / "DaocUnity" / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.6.6f1\n")
            hub_root = Path(tmp) / "Editors"
            (hub_root / "6000.6.6f1").mkdir(parents=True)
            hub_bin = Path(tmp) / "Unity Hub"
            hub_bin.write_text("#!/bin/sh\n")
            cfg = {"delivery_platform": "file", "delivery_build_command": "bash tools/package_ios.sh", "delivery_artifact": ".local/*.ipa"}

            with mock.patch.dict(os.environ, {"UNITY_HUB_EDITOR_ROOT": str(hub_root), "UNITY_HUB_BIN": str(hub_bin)}):
                status = delivery_setup.unity_ios_status(root, cfg)
                self.assertIsNotNone(status)
                self.assertFalse(status["ready"])
                self.assertTrue(status["can_install"])
                self.assertEqual(status["version"], "6000.6.6f1")

                def fake_run(cmd, **kwargs):
                    (hub_root / "6000.6.6f1" / "PlaybackEngines" / "iOSSupport").mkdir(parents=True)
                    return mock.Mock(returncode=0, stdout="", stderr="")

                with mock.patch("subprocess.run", side_effect=fake_run) as run_mock:
                    res = delivery_setup.install_unity_ios(root, cfg)
                self.assertTrue(res["ok"])
                self.assertEqual(run_mock.call_args[0][0], [str(hub_bin), "--", "--headless", "install-modules", "--version", "6000.6.6f1", "-m", "ios", "--cm"])
                self.assertTrue(delivery_setup.unity_ios_status(root, cfg)["ready"])

    def test_delivery_page_offers_modal_approved_unity_ios_install(self):
        for bit in ('id="prereq-unity"', 'id="install-unity-ios-btn"', 'formDialog(\n      "Install Unity iOS Build Support?"',
                    'api("delivery/unity-ios"', 'confirmed: true'):
            self.assertIn(bit, HELPERS)


class DeliveryIdentityAndIsolationTests(unittest.TestCase):
    def test_just_me_uses_authenticated_email_never_git_or_auth_sources(self):
        from unittest import mock
        import tempfile
        from orchestrator.web import server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator").mkdir()
            with mock.patch.object(server, "read_settings", return_value={}), \
                 mock.patch.object(server, "list_jobs", return_value=[]), \
                 mock.patch.object(server, "distribution_gaps", return_value=[]), \
                 mock.patch.object(server, "repo_web_url", return_value=""), \
                 mock.patch.object(server, "base_branch", return_value="main"), \
                 mock.patch.object(server, "archived_feature_jobs", return_value=[]), \
                 mock.patch.object(server, "allowed_auth_sources", return_value={"git@example.org": "git", "owner@example.org": "owner"}), \
                 mock.patch.object(server.delivery_view, "overview", return_value={"testers": {"groups": []}}), \
                 mock.patch.object(server, "git", return_value="abc123\x00subject\x00now\x00Author"):
                res_member = server.delivery_overview(root, user_email="member@example.org")
                self.assertEqual(res_member["user_email"], "member@example.org")
                res_anon = server.delivery_overview(root, user_email=None)
                self.assertEqual(res_anon["user_email"], "")

    def test_delivery_uses_isolated_worktree_instead_of_checkout(self):
        repo = Path(__file__).resolve().parents[1]
        smoke = (repo / "orchestrator" / "scripts" / "smoke_test_delivery.py").read_text()
        deliver = (repo / "orchestrator" / "scripts" / "deliver_build.py").read_text()
        from orchestrator.web import server

        self.assertIn("worktrees.scratch(ROOT, branch", smoke)
        self.assertIn("ORCHESTRATOR_DELIVERY_WORKTREE", smoke)
        self.assertNotIn('["git", "checkout"', smoke)
        self.assertIn("ORCHESTRATOR_DELIVERY_WORKTREE", deliver)
        self.assertNotIn("distribute", server.FOLDER_GIT_ACTIONS)


if __name__ == "__main__":
    unittest.main()
