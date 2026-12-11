"""Migration and synthetic provider contract tests; not native OpenCode tests."""
import json
import tempfile
import unittest
from pathlib import Path

from native_smoke import Fixture
from workflows import PRIORITY, migration


class WorkflowsTests(unittest.TestCase):
    def test_migration_keeps_templates_agents_and_explicit_subagent_readonly(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'commands').mkdir()
            (root/'prompts'/'agents').mkdir(parents=True)
            old={'command':{},'agent':{}}
            for name,agent in PRIORITY.items():
                old['command'][name]={'agent':agent,'subtask':True,'description':name}
                old['agent'][agent]={'mode':'subagent','description':agent,'tools':{'write':True}}
                (root/'commands'/f'{name}.md').write_text('---\nagent: '+agent+'\n---\n# Original '+name+'\n$ARGUMENTS\n')
                (root/'prompts'/'agents'/f'{agent}.txt').write_text('Original '+agent+'\n')
            commands,agents,evidence=migration(old,root)
            self.assertEqual(set(commands),set(PRIORITY))
            self.assertEqual(set(agents),set(PRIORITY.values()))
            for name,agent in PRIORITY.items():
                self.assertTrue(commands[name]['subagent'])
                self.assertEqual(commands[name]['agent'],agent)
                self.assertIn('$ARGUMENTS',commands[name]['template'])
                self.assertEqual(agents[agent]['permissions'][0]['effect'],'deny')
                self.assertNotIn('write',[x['action'] for x in agents[agent]['permissions']])
                self.assertEqual(evidence[name]['heading'],'# Original '+name)
            with self.assertRaises(ValueError):
                migration(old,root,{})
            (root/'commands'/'plan.md').write_text('---\n---\n# Plan\n!`echo unsafe`\n$ARGUMENTS')
            with self.assertRaises(ValueError):
                migration(old,root)

    def test_child_observation_requires_original_template_agent_and_primary_session(self):
        f=Fixture([],{'plan':{'heading':'# Plan Command','agent_signature':'Original planner','agent':'planner'}})
        messages=[{'role':'user','content':'# Plan Command ECC_R104_COMMAND_plan'}, {'role':'system','content':'Original planner'}]
        data={'model':'probe','messages':messages}
        f.reply(data,{'kind':'title','sessionID':'s1'})
        self.assertFalse(f.command_observations)
        f.reply(data,{'kind':'primary'})
        self.assertFalse(f.command_observations)
        reply=json.loads(f.reply(data,{'kind':'primary','sessionID':'s1'}))
        self.assertEqual(reply['choices'][0]['message']['content'],'ECC_R104_COMMAND_DONE_plan')
        self.assertEqual(f.command_observations['plan']['sessionID'],'s1')
        self.assertFalse(f.done)
        f.reply(data,{'kind':'primary','sessionID':'s2'})
        self.assertTrue(f.errors)

    def test_parent_replay_ignores_interleaved_native_command_requests(self):
        spec={'plan':{'heading':'# Plan Command','agent_signature':'Original planner','agent':'planner'}}
        f=Fixture([('ecc-command-probe',{'name':'plan'},'ECC command admitted: plan')],spec,parent_message='parent marker')
        tools=[{'function':{'name':'ecc-command-probe'}}]
        parent=[{'role':'user','content':'parent marker'}]
        def req(messages,sid,kind='primary'):
            return json.loads(f.reply({'model':'probe','messages':messages,'tools':tools},{'kind':kind,'sessionID':sid}))
        call=req(parent,'parent')['choices'][0]['message']['tool_calls'][0]
        req([{'role':'user','content':'unrelated command root'}],'command-root')
        req(parent,'parent','title')
        req([{'role':'user','content':'# Plan Command ECC_R104_COMMAND_plan'}, {'role':'system','content':'Original planner'}],'child')
        self.assertFalse(f.calls[0]['replayed'])
        self.assertFalse(f.errors)
        self.assertEqual(f.other_primary_ids,{'command-root'})
        self.assertEqual(f.auxiliary_requests,1)
        self.assertEqual(f.command_observations['plan']['sessionID'],'child')
        result=parent+[{'role':'assistant','tool_calls':[call]}, {'role':'tool','tool_call_id':call['id'],'content':'ECC command admitted: plan'}]
        self.assertEqual(req(result,'parent')['choices'][0]['message']['content'],f.marker)
        self.assertTrue(f.done)
        self.assertTrue(f.calls[0]['replayed'])
        self.assertTrue(f.calls[0]['result_matches'])

    def test_parent_replay_rejects_wrong_result_and_identity(self):
        tools=[{'function':{'name':'changed-files'}}]
        messages=[{'role':'user','content':'resume marker'}]
        meta={'kind':'primary','sessionID':'original'}
        f=Fixture([('changed-files',{},'example.js')],parent_message='resume marker',parent_id='original')
        data={'model':'probe','messages':messages,'tools':tools}
        with self.assertRaises(ValueError):
            f.reply(data,{})
        f.reply(data,{'kind':'primary','sessionID':'wrong'})
        self.assertIn('ambiguous parent session',f.errors)
        self.assertFalse(f.calls)
        f=Fixture([('changed-files',{},'example.js')],parent_message='resume marker',parent_id='original')
        call=json.loads(f.reply(data,meta))['choices'][0]['message']['tool_calls'][0]
        f.reply({**data,'messages':messages+[{'role':'assistant','tool_calls':[call]}, {'role':'tool','tool_call_id':call['id'],'content':'wrong result'}]},meta)
        self.assertFalse(f.done)
        self.assertTrue(f.errors)

if __name__=='__main__':
    unittest.main()
