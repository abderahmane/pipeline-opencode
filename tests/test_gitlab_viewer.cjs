'use strict';
// Le viewer ne suppose pas gitlab.com pour les liens : préfixe et port préservés.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('le rendu conserve le lien HTTPS de la MR GitLab auto-hébergée', async () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'log-viewer.js'), 'utf8');
  const match = source.match(/<script[^>]*>([\s\S]*?)<\/script>/);
  assert.ok(match);
  const elements = new Map();
  function getElement(id) {
    if (!elements.has(id)) elements.set(id, {
      innerHTML: '', textContent: '', value: '', checked: false,
      classList: { add() {}, remove() {}, toggle() {} },
      addEventListener() {}, scrollTop: 0, clientHeight: 1, scrollHeight: 1,
    });
    return elements.get(id);
  }
  const url = 'https://gitlab.example:8443/gitlab/division/r/-/merge_requests/17';
  const ctx = vm.createContext({
    AbortController, setTimeout, clearTimeout, window:{addEventListener(){}},
    document: {hidden:false, addEventListener(){}, getElementById: getElement, querySelectorAll: () => [], createElement: () => ({}) },
    location: { search: '' }, history: { replaceState() {} },
    URL, URLSearchParams, TextDecoder, atob, setInterval() {},
    fetch: async url => ({ ok: true, status: 200, json: async () => url.startsWith('api/history-page') ? {records:[
      { started_at: new Date().toISOString(), outcome: 'completed', branch_name: 'f',
        tasks_ok: 1, tasks_ko: 0, duration_sec: 1,
        repo_results: [{ repo_name: 'r', status: 'mr_created', mr_url:
          'https://gitlab.example:8443/gitlab/division/r/-/merge_requests/17' }] },
    ],snapshot:'x',next_offset:null} : url.startsWith('api/stats') ? {} : [] }),
  });
  vm.runInContext(match[1], ctx);
  await vm.runInContext('refreshHistory()', ctx);
  const rendered = getElement('history-rows').innerHTML;
  assert.ok(rendered.includes('href="' + url + '"'));
  assert.ok(rendered.includes('rel="noopener noreferrer"'));
});