const $ = (selector) => document.querySelector(selector);
const STATUS = {
  pending: { label: '대기 중', className: 'wait' },
  processing: { label: '처리 중', className: 'wait' },
  indexed: { label: '색인 완료', className: 'done' },
  failed: { label: '실패', className: 'fail' },
};
let timer = null;
let uploading = 0;

let noticeTimer = null;
function notice(message, isError = false) {
  const box = $('#notice');
  box.textContent = message;
  box.className = 'notice' + (isError ? ' error' : '');
  box.hidden = !message;
  // 진행 안내는 스스로 사라지고, 오류는 남겨둡니다.
  clearTimeout(noticeTimer);
  if (message && !isError) noticeTimer = setTimeout(() => { $('#notice').hidden = true; }, 8000);
}

function formatDate(value) {
  if (!value) return '—';
  const date = new Date(value);
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}.${pad(date.getMonth() + 1)}.${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function row(document_) {
  const state = STATUS[document_.status] || { label: document_.status, className: 'wait' };
  const item = document.createElement('article');
  item.className = 'doc-item';

  const main = document.createElement('div');
  main.className = 'doc-main';
  const title = document.createElement('strong');
  title.textContent = document_.title;
  const meta = document.createElement('span');
  meta.className = 'doc-meta';
  const chunks = document_.chunk_count ? ` · 청크 ${document_.chunk_count}개` : '';
  meta.textContent = `${document_.source_type.toUpperCase()} · ${formatDate(document_.indexed_at || document_.created_at)}${chunks}`;
  main.append(title, meta);
  if (document_.error) {
    const error = document.createElement('span');
    // 색인은 됐지만 내용이 빈약한 경우는 경고로, 실패는 오류로 보여줍니다.
    error.className = document_.status === 'failed' ? 'doc-error' : 'doc-warning';
    error.textContent = (document_.status === 'failed' ? '' : '⚠ ') + document_.error;
    main.append(error);
  }

  const badge = document.createElement('span');
  badge.className = 'doc-status ' + state.className;
  badge.textContent = state.label;

  const actions = document.createElement('div');
  actions.className = 'doc-actions';
  if (document_.status === 'failed') {
    const retry = document.createElement('button');
    retry.className = 'ghost-button';
    retry.textContent = '다시 시도';
    retry.onclick = () => act(`/api/documents/${document_.id}/retry`, 'POST', '다시 수집하고 있습니다.');
    actions.append(retry);
  }
  const remove = document.createElement('button');
  remove.className = 'ghost-button danger';
  remove.textContent = '삭제';
  remove.onclick = () => {
    if (!confirm(`"${document_.title}" 문서와 검색 색인을 모두 삭제할까요?`)) return;
    act(`/api/documents/${document_.id}`, 'DELETE', '삭제했습니다.');
  };
  actions.append(remove);

  item.append(main, badge, actions);
  return item;
}

async function act(url, method, message) {
  try {
    const response = await fetch(url, { method });
    if (!response.ok) throw new Error((await response.json()).detail || '처리하지 못했습니다.');
    notice(message);
    load();
  } catch (error) {
    notice(error.message, true);
  }
}

async function load() {
  try {
    const response = await fetch('/api/documents');
    if (!response.ok) throw new Error('목록을 불러오지 못했습니다.');
    const { documents, busy } = await response.json();
    const list = $('#doc-list');
    list.replaceChildren();
    if (!documents.length) {
      const empty = document.createElement('p');
      empty.className = 'history-empty';
      empty.textContent = `아직 올린 문서가 없습니다. 문서를 올리면 ${window.modelNameWith ? window.modelNameWith('이/가') : 'AI가'} 그 내용을 근거로 답변합니다.`;
      list.append(empty);
    }
    for (const item of documents) list.append(row(item));

    const count = (status) => documents.filter((d) => d.status === status).length;
    $('#stat-total').textContent = documents.length;
    $('#stat-indexed').textContent = count('indexed');
    $('#stat-processing').textContent = count('pending') + count('processing');
    $('#stat-failed').textContent = count('failed');
    $('#stat-chunks').textContent = documents.reduce((sum, d) => sum + (d.chunk_count || 0), 0);

    // 처리 중인 문서가 있는 동안만 폴링합니다.
    clearTimeout(timer);
    if (busy || uploading) timer = setTimeout(load, 2000);
  } catch (error) {
    notice(error.message, true);
  }
}

async function upload(files) {
  const accepted = [...files].filter((file) => /\.(pdf|hwp|hwpx|docx|pptx|xlsx|txt|md)$/i.test(file.name));
  const rejected = [...files].length - accepted.length;
  if (rejected) notice(`지원하지 않는 형식 ${rejected}건을 건너뛰었습니다.`, true);
  if (!accepted.length) return;

  uploading += accepted.length;
  $('#drop').classList.add('busy');
  for (const file of accepted) {
    const body = new FormData();
    body.append('file', file);
    try {
      const response = await fetch('/api/documents', { method: 'POST', body });
      if (!response.ok) throw new Error((await response.json()).detail || '업로드하지 못했습니다.');
      notice(`${file.name} 업로드 완료. 색인을 만들고 있습니다.`);
    } catch (error) {
      notice(`${file.name}: ${error.message}`, true);
    } finally {
      uploading -= 1;
    }
    load();
  }
  $('#drop').classList.remove('busy');
}

const drop = $('#drop');
drop.addEventListener('submit', (event) => event.preventDefault());
drop.addEventListener('dragover', (event) => { event.preventDefault(); drop.classList.add('over'); });
drop.addEventListener('dragleave', () => drop.classList.remove('over'));
drop.addEventListener('drop', (event) => {
  event.preventDefault();
  drop.classList.remove('over');
  upload(event.dataTransfer.files);
});
$('#file').addEventListener('change', (event) => { upload(event.target.files); event.target.value = ''; });
$('#refresh').onclick = load;
$('#menu').onclick = () => document.body.classList.toggle('menu-open');
$('#shade').onclick = () => document.body.classList.remove('menu-open');
load();
