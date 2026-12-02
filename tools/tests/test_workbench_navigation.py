"""Reopening an interview must use the service that owns its session."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "web/static/workbench.js"


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class WorkbenchBackNavigationTests(unittest.TestCase):
    def test_internal_entries_survive_replace_and_direct_links_stay_in_the_workbench(self):
        source = SCRIPT.read_text(encoding="utf-8")
        routes = source[source.index("  function recordRoute("):source.index("  function recordTask(")]
        harness = """
const assert = require('node:assert/strict');
const state = {mode:'user'};
const openContext = () => ({id:'wb_current'});
const back = {setAttribute() {}};
const $ = () => back;
const location = {hash:'#workbench/jobs'};
const entries = [null];
let index = 0;
const history = {
  get state() { return entries[index]; },
  pushState(entry, _, hash) { entries.splice(++index, Infinity, entry); location.hash = hash; },
  replaceState(entry, _, hash) { entries[index] = entry; location.hash = hash; },
  back() { assert.ok(index > 0); location.hash = '#workbench/'+entries[--index].workbench; }
};
const navigate = (name, options) => recordRoute(name, options, options.replace);
""" + routes + """
recordRoute('jobs', {}, true);
assert.equal(back.hidden, false);
goBack();
assert.equal(index, 0);
assert.equal(history.state.workbench, 'start');
assert.equal(back.hidden, true);
recordRoute('jobs', {jobsEntry:'jd'});
recordRoute('jobs', {jobsEntry:'jd'});
assert.equal(index, 1);
recordRoute('jobs', {jobsTab:'collect'});
recordRoute('jobs', {...history.state, restoring:true}, true);
assert.equal(history.state.canGoBack, true);
recordRoute('task-history');
goBack();
assert.equal(history.state.jobsTab, 'collect');
goBack();
assert.equal(history.state.jobsEntry, 'jd');
assert.equal(history.state.taskId, 'wb_current');
state.mode = 'demo';
recordRoute('settings');
goBack();
assert.equal(history.state.workbench, 'start');
assert.equal(history.state.mode, 'demo');
"""
        result = subprocess.run([shutil.which("node"), "-e", harness],
                                capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class WorkbenchInterviewNavigationTests(unittest.TestCase):
    def open_interview(self, options):
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("  async function openCapability(")
        function = source[start:source.index("  function showArtifact(", start)]
        harness = """
const calls = {contexts: [], comprehensive: [], project: []};
const capability = () => ({available: true});
const navigate = () => {};
const window = {
  OfferPilotAgent: {selectContext: async value => {
    calls.contexts.push(value);
    if (value.interview_id && value.interview_id.startsWith('ci_')) {
      throw new Error('Comprehensive sessions are not project-interview contexts');
    }
  }},
  OfferPilotComprehensive: {openSession: async id => calls.comprehensive.push(id)},
  OfferPilotCareer: {openInterview: async id => calls.project.push(id)}
};
""" + function + """
openCapability('interview', OPTIONS).then(() => {
  process.stdout.write(JSON.stringify(calls));
}).catch(error => {console.error(error.message); process.exitCode = 1;});
""".replace("OPTIONS", json.dumps(options))
        result = subprocess.run(
            [shutil.which("node"), "-e", harness], capture_output=True,
            text=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_comprehensive_reopens_without_binding_a_project_interview(self):
        result = self.open_interview({
            "interview_kind": "comprehensive", "interview_id": "ci_owned",
        })
        self.assertEqual(result, {
            "contexts": [], "comprehensive": ["ci_owned"], "project": [],
        })

    def test_comprehensive_preparation_opens_without_a_previous_session(self):
        result = self.open_interview({"interview_kind": "comprehensive"})
        self.assertEqual(result, {
            "contexts": [], "comprehensive": [None], "project": [],
        })

    def test_starting_another_session_restores_the_tasks_latest_session(self):
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("  function followTaskInterview(")
        functions = source[start:source.index("  function jobChoiceFor(", start)]
        harness = """
const assert = require('node:assert/strict');
const previous = {workbench:'interview', mode:'user', taskId:'wb_task', comprehensiveSessionId:'ci_first', showRecap:true};
const history = {state:previous};
const location = {hash:'#workbench/interview'};
const state = {mode:'user'};
const current = 'interview';
const mainSections = ['interview'];
let routeEpoch = 0;
let ready = false;
const opened = [];
const openContext = () => ({id:'wb_task', progress:{comprehensive_session_id:'ci_second', comprehensive_recap_ready:ready}});
const recordRoute = (name, options, replace) => {
  assert.equal(name,'interview');
  assert.equal(replace,true);
  history.state = options;
};
const navigate = () => {};
const window = {
  OfferPilotAgent:{restoreTask: async id => assert.equal(id,'wb_task')},
  OfferPilotComprehensive:{openSession:async (id, options) => opened.push([id, options.showRecap])}
};
""" + functions + """
(async () => {
  followTaskInterview('wb_other');
  await restoreRoute();
  assert.deepEqual(opened.pop(), ['ci_first', true]);
  followTaskInterview('wb_task');
  await restoreRoute();
  assert.deepEqual(opened.pop(), ['ci_second', false]);
  ready = true;
  await restoreRoute();
  assert.deepEqual(opened.pop(), ['ci_second', true]);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", harness], capture_output=True,
            text=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_history_hides_previous_interview_before_restoring_another_task(self):
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("  async function restoreRoute(")
        function = source[start:source.index("  function jobChoiceFor(", start)]
        harness = """
const assert = require('node:assert/strict');
const history = {state:{workbench:'interview', mode:'user', taskId:'wb_target', comprehensiveSessionId:'ci_target', showRecap:true}};
const location = {hash:'#workbench/interview'};
const state = {mode:'user'};
const current = 'interview';
const mainSections = ['interview'];
let routeEpoch = 0;
const previousPanel = {hidden:false};
const document = {getElementById:id => {
  assert.equal(id,'view-interview');
  return previousPanel;
}};
let assistantOpen = true;
const setAssistantOpen = value => {assistantOpen = value;};
const notice = () => {};
const openContext = () => ({id:'wb_previous'});
const calls = [];
const navigate = name => calls.push(name);
const window = {
  OfferPilotAgent:{restoreTask:async id => {
    assert.equal(id,'wb_target');
    calls.push([previousPanel.hidden, assistantOpen]);
  }},
  OfferPilotComprehensive:{openSession:async id => calls.push(id)}
};
""" + function + """
restoreRoute().then(() => {
  assert.deepEqual(calls, [[true, false], 'ci_target', 'interview']);
}).catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", harness], capture_output=True,
            text=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_comprehensive_keeps_the_selected_job_context(self):
        result = self.open_interview({
            "interview_kind": "comprehensive", "interview_id": "ci_owned",
            "job_id": "job_owned",
        })
        self.assertEqual(result["contexts"], [{"job_id": "job_owned"}])
        self.assertEqual(result["comprehensive"], ["ci_owned"])

    def test_project_interview_still_binds_its_agent_context(self):
        result = self.open_interview({
            "interview_kind": "project", "interview_id": "opuser_owned",
        })
        self.assertEqual(result, {
            "contexts": [{"interview_id": "opuser_owned"}],
            "comprehensive": [], "project": ["opuser_owned"],
        })
