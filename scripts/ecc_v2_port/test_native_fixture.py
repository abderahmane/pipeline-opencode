"""Protocol tests with synthetic provider requests; no OpenCode process here."""
import hashlib
import json
import unittest

from native_smoke import (
    CASES,
    Fixture,
    completion,
    native_call_evidence,
    vault_roundtrip,
)


class NativeFixtureTests(unittest.TestCase):
    def test_all_correlated(self):
        f=Fixture()
        tools=[{'function':{'name':name.replace('-','_')}} for name,_,_ in CASES]
        messages=[]
        for name,args,expected in CASES:
            reply=json.loads(f.reply({'model':'probe','messages':messages,'tools':tools}))
            call=reply['choices'][0]['message']['tool_calls'][0]
            self.assertEqual(call['function']['name'],name.replace('-','_'))
            self.assertEqual(json.loads(call['function']['arguments']),args)
            messages.extend([{'role':'assistant','tool_calls':[call]},
                             {'role':'tool','tool_call_id':call['id'],'content':expected or 'edited'}])
        reply=json.loads(f.reply({'model':'probe','messages':messages,'tools':tools}))
        self.assertEqual(reply['choices'][0]['message']['content'],f.marker)
        self.assertTrue(f.done)
        self.assertFalse(f.errors)
        self.assertTrue(all(c['replayed'] and c['result_matches'] for c in f.calls))

    def test_wrong_id_is_not_pass(self):
        f=Fixture()
        tools=[{'function':{'name':'edit'}}]
        reply=json.loads(f.reply({'model':'probe','messages':[],'tools':tools}))
        call=reply['choices'][0]['message']['tool_calls'][0]
        f.reply({'model':'probe','messages':[{'role':'assistant','tool_calls':[call]},
                 {'role':'tool','tool_call_id':'wrong','content':'edited'}],'tools':tools})
        self.assertFalse(f.done)
        self.assertTrue(f.errors)

    def test_missing_tool_is_not_pass(self):
        f=Fixture()
        f.reply({'model':'probe','messages':[],'tools':[{'function':{'name':'read'}}]})
        self.assertFalse(f.done)
        self.assertTrue(f.errors)

    def test_vault_roundtrip_requires_real_correlated_native_outputs(self):
        initial, resumed = Fixture([]), Fixture([])
        initial.calls = [{'name':'ecc-memory-save','id':'save'}]
        resumed.calls = [{'name':'ecc-memory-search','id':'search'}]
        def event(name, cid, result, sid='parent', status='completed'):
            return json.dumps({'type':'tool_use','sessionID':sid,'part':{'id':cid,'tool':name,
                'state':{'status':status,'output':json.dumps(result)}}})
        saved = {'id':'mem_123','trust':'unreviewed','scope':'project'}
        found = {'trust':'unreviewed','results':[{'id':'mem_123','title':'ECC R105 lesson',
                 'trust':'unreviewed','excerpt':'R105_VAULT_PERSISTENCE_MARKER'}]}
        first = event('ecc-memory-save','save',saved)
        second = event('ecc-memory-search','search',found)
        self.assertTrue(vault_roundtrip(first,second,'parent',initial,resumed))
        self.assertFalse(vault_roundtrip(first,second,'different',initial,resumed))
        self.assertFalse(vault_roundtrip(first,second+'\n'+second,'parent',initial,resumed))
        self.assertFalse(vault_roundtrip(first,event('ecc-memory-search','search',found,status='error'),'parent',initial,resumed))
        found['results'][0]['id'] = 'mem_other'
        self.assertFalse(vault_roundtrip(first,event('ecc-memory-search','search',found),'parent',initial,resumed))

    def test_native_evidence_requires_exact_result_and_shell_exit(self):
        f = Fixture([('shell', {'command': 'npm run test'}, 'ok')])
        f.calls = [{'id': 'call_1', 'name': 'shell', 'native_name': 'shell',
                    'arguments': {'command': 'npm run test'}, 'replayed': True,
                    'result_matches': True, 'result_sha256': hashlib.sha256(b'ok').hexdigest()}]
        def event(**changes):
            state = {'status': 'completed', 'input': {'command': 'npm run test'}, 'output': 'ok',
                     'metadata': {'metadata': {'status': 'completed', 'truncated': False, 'exit': 0}}}
            state.update(changes)
            return json.dumps({'type': 'tool_use', 'sessionID': 'parent', 'part': {
                'id': 'call_1', 'sessionID': 'parent', 'tool': 'shell', 'state': state}})
        good = event()
        self.assertTrue(native_call_evidence(good, f, 'parent')['ok'])
        for invalid in (event(status='error'), event(output='ok but different'),
                        event(input={'command': 'other'}), event(metadata={}),
                        event(metadata={'metadata': {'status': 'completed', 'truncated': False, 'exit': 1}}),
                        event(metadata={'metadata': {'status': 'completed', 'truncated': True, 'exit': 0}}),
                        event(metadata={'metadata': {'status': 'completed', 'truncated': False, 'exit': False}}),
                        good+'\n'+good, '', good+'\n'+json.dumps({'type': 'error', 'sessionID': 'parent'})):
            with self.subTest(invalid=invalid):
                self.assertFalse(native_call_evidence(invalid, f, 'parent')['ok'])
        self.assertFalse(native_call_evidence(good, f, 'wrong')['ok'])
        self.assertFalse(native_call_evidence(good, f, None)['ok'])
        other = json.loads(good)
        other['part']['id'] = 'unexpected'
        self.assertFalse(native_call_evidence(good+'\n'+json.dumps(other), f, 'parent')['ok'])
        other['sessionID'] = 'child'
        self.assertTrue(native_call_evidence(good+'\n'+json.dumps(other), f, 'parent')['ok'])

    def test_stream(self):
        self.assertTrue(completion(True,'test').endswith(b'data: [DONE]\n\n'))


if __name__=='__main__':
    unittest.main()
