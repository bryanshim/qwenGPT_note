const $ = (selector) => document.querySelector(selector);
// 같은 브라우저를 여러 사람이 써도 대화가 섞이지 않게 로그인 아이디별로 저장합니다.
const storageKey = 'qwen-conversations-v1' + (window.QWEN_SESSION?.auth && window.QWEN_SESSION.login_id ? ':' + window.QWEN_SESSION.login_id : '');
let chats = [];
try { chats = JSON.parse(localStorage.getItem(storageKey) || '[]'); if (!Array.isArray(chats)) chats = []; chats = chats.filter(c => typeof c.id === 'string' && typeof c.title === 'string' && Array.isArray(c.messages) && c.messages.every(m => ['user', 'assistant'].includes(m.role) && typeof m.content === 'string')); } catch { chats = []; }
let activeId = null;
let controller = null;
let busy = false;
let pending = [];        // 전송 대기 중인 이미지 (data URL)
const MAX_IMAGES = 4;
const MAX_EDGE = 1280;   // 긴 변 기준. 그대로 보내면 요청이 수 MB로 불어납니다.
const persist = () => {
  try { localStorage.setItem(storageKey, JSON.stringify(chats)); }
  catch {
    // 이미지까지 담으면 저장 한도를 쉽게 넘습니다. 넘치면 이미지를 버리고 글만 남깁니다.
    try {
      const slim = chats.map(c => ({ ...c, messages: c.messages.map(({ images, ...rest }) => rest) }));
      localStorage.setItem(storageKey, JSON.stringify(slim));
    } catch { /* 저장이 불가능해도 대화는 계속됩니다. */ }
  }
};
const activeChat = () => chats.find(c => c.id === activeId);
function createChatId() {
  if (typeof globalThis.crypto?.randomUUID === 'function') return globalThis.crypto.randomUUID();
  return Date.now().toString(36) + '-' + Math.random().toString(36).slice(2) + '-' + Math.random().toString(36).slice(2);
}

function renderHistory() {
  $('#history').replaceChildren();
  $('#history-count').textContent = chats.length;
  if (!chats.length) { const hint = document.createElement('div'); hint.className = 'history-empty'; hint.textContent = '새로운 대화를 시작해 보세요.\n대화가 여기에 보관됩니다.'; $('#history').append(hint); }
  for (const chat of chats) {
    const button = document.createElement('button');
    button.className = 'history-item' + (chat.id === activeId ? ' active' : '');
    button.textContent = '◌  ' + chat.title;
    button.title = chat.title;
    button.onclick = () => { if (busy) return; activeId = chat.id; render(); document.body.classList.remove('menu-open'); };
    $('#history').append(button);
  }
}
function addMessage(role, content, error = false, sources = null, images = null) {
  const row = document.createElement('article');
  row.className = 'message ' + role + (error ? ' error' : '');
  if (role === 'assistant') { const label = document.createElement('div'); label.className = 'assistant-label'; label.innerHTML = '<span>✳</span> ' + (window.MODEL_NAME || 'Gemma'); row.append(label); }
  const bubble = document.createElement('div'); bubble.className = 'bubble'; row.append(bubble);
  if (role === 'assistant' && !error) setAnswer(bubble, content); else bubble.textContent = content;
  $('#messages').append(row);
  if (Array.isArray(images) && images.length) addThumbs(row, images);
  if (Array.isArray(sources) && sources.length) addSources(row, sources);
  if (role === 'assistant' && content && !error) addCopy(row, bubble);
  return { row, bubble };
}
function addSources(row, sources) {
  row.querySelector('.sources')?.remove();
  const details = document.createElement('details'); details.className = 'sources';
  const isWeb = sources.some(source => source.kind === 'web');
  const summary = document.createElement('summary');
  summary.textContent = isWeb ? `웹 검색 결과 ${sources.length}건` : `참고한 문서 ${sources.length}건`;
  details.append(summary);
  const list = document.createElement('ol');
  for (const source of sources) {
    const item = document.createElement('li');
    let title;
    if (source.url) {
      // 웹 결과는 원문을 바로 열 수 있게 링크로 보여줍니다.
      title = document.createElement('a');
      title.href = source.url; title.target = '_blank'; title.rel = 'noopener noreferrer';
      title.title = source.url;
    } else {
      title = document.createElement('span');
    }
    title.className = 'source-title'; title.textContent = source.title || '제목 없음';
    const score = document.createElement('span'); score.className = 'source-score';
    score.textContent = source.kind === 'web' ? '웹' : Number(source.score).toFixed(3);
    item.append(title, score); list.append(item);
  }
  details.append(list);
  // 복사 버튼보다 앞에 오도록 말풍선 바로 뒤에 넣습니다.
  row.querySelector('.bubble').after(details);
}
function downscale(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const image = new Image();
    image.onload = () => {
      const scale = Math.min(1, MAX_EDGE / Math.max(image.width, image.height));
      const canvas = document.createElement('canvas');
      canvas.width = Math.round(image.width * scale);
      canvas.height = Math.round(image.height * scale);
      canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
      URL.revokeObjectURL(url);
      // 화면 캡처는 글자가 많아 PNG보다 JPEG 품질을 조금 높게 둡니다.
      resolve(canvas.toDataURL('image/jpeg', 0.85));
    };
    image.onerror = () => { URL.revokeObjectURL(url); reject(new Error('이미지를 읽지 못했습니다.')); };
    image.src = url;
  });
}

async function addImages(files) {
  const images = [...files].filter(file => file && file.type.startsWith('image/'));
  if (!images.length) return;
  for (const file of images) {
    if (pending.length >= MAX_IMAGES) break;
    try { pending.push(await downscale(file)); } catch { /* 한 장이 실패해도 나머지는 붙입니다. */ }
  }
  renderPending();
}

function renderPending() {
  const box = $('#attachments');
  box.replaceChildren();
  box.hidden = !pending.length;
  pending.forEach((src, index) => {
    const item = document.createElement('div'); item.className = 'attachment';
    const thumb = document.createElement('img'); thumb.src = src; thumb.alt = `첨부 이미지 ${index + 1}`;
    const remove = document.createElement('button');
    remove.type = 'button'; remove.className = 'attachment-remove';
    remove.textContent = '×'; remove.setAttribute('aria-label', '이미지 제거');
    remove.onclick = () => { pending.splice(index, 1); renderPending(); updateInput(); };
    item.append(thumb, remove); box.append(item);
  });
}

function addThumbs(row, images) {
  const box = document.createElement('div'); box.className = 'message-images';
  for (const src of images) {
    const thumb = document.createElement('img'); thumb.src = src; thumb.alt = '첨부 이미지';
    thumb.onclick = () => window.open(src, '_blank', 'noopener');
    box.append(thumb);
  }
  row.querySelector('.bubble').before(box);
}

function setAnswer(bubble, text) {
  // 마크다운 원문은 복사 버튼을 위해 따로 보관합니다.
  bubble.dataset.raw = text;
  bubble.innerHTML = renderMarkdown(text);
}
function addCopy(row, bubble) {
  row.querySelector('.copy-button')?.remove();
  const button = document.createElement('button'); button.className = 'copy-button'; button.textContent = '복사';
  button.onclick = async () => { try { await navigator.clipboard.writeText(bubble.dataset.raw || bubble.textContent); button.textContent = '복사됨 ✓'; setTimeout(() => button.textContent = '복사', 1800); } catch { button.textContent = '복사할 수 없습니다'; } };
  row.append(button);
}
function render() {
  const messages = activeChat()?.messages || [];
  $('#welcome').hidden = messages.length > 0;
  $('#messages').replaceChildren();
  for (const m of messages) addMessage(m.role, m.content, false, m.sources, m.images);
  renderHistory(); scrollDown();
}
function scrollDown() { $('#conversation').scrollTop = $('#conversation').scrollHeight; }
function updateInput() {
  $('#prompt').style.height = 'auto'; $('#prompt').style.height = Math.min($('#prompt').scrollHeight, 180) + 'px';
  $('#send').disabled = !busy && !$('#prompt').value.trim() && !pending.length;
  $('#send').textContent = busy ? '■' : '↑'; $('#send').setAttribute('aria-label', busy ? '답변 생성 중지' : '메시지 보내기');
}
function newChat() { if (busy) return; activeId = null; $('#prompt').value = ''; render(); updateInput(); $('#prompt').focus(); document.body.classList.remove('menu-open'); }

async function submit(text) {
  if (busy || (!text.trim() && !pending.length)) return;
  const attached = pending.slice();
  pending = []; renderPending();
  let chat = activeChat();
  if (!chat) { chat = { id: createChatId(), title: (text.trim() || '이미지 질문').slice(0, 30), messages: [] }; chats.unshift(chat); activeId = chat.id; }
  const userMessage = { role: 'user', content: text.trim() || '이 이미지에 대해 설명해 줘.' };
  if (attached.length) userMessage.images = attached;
  chat.messages.push(userMessage);
  $('#prompt').value = ''; persist(); render();
  busy = true; controller = new AbortController(); updateInput();
  const { row, bubble } = addMessage('assistant', '생각을 정리하고 있어요…'); bubble.classList.add('typing'); scrollDown();
  let answer = ''; let completed = false; let sources = [];
  try {
    const response = await fetch('/api/chat', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ messages: chat.messages }), signal: controller.signal });
    if (!response.ok) { const data = await response.json(); throw new Error(data.error || '요청을 처리하지 못했습니다.'); }
    const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
    function parseLine(line) {
      if (!line.startsWith('data:')) return;
      const data = line.slice(5).trim(); if (!data) return;
      if (data === '[DONE]') { completed = true; return; }
      const chunk = JSON.parse(data); if (chunk.error) throw new Error(typeof chunk.error === 'string' ? chunk.error : chunk.error.message || '응답 오류가 발생했습니다.');
      if (Array.isArray(chunk.sources) && chunk.sources.length) { sources = chunk.sources; addSources(row, sources); }
      const content = chunk.choices?.[0]?.delta?.content;
      if (content) { const nearBottom = $('#conversation').scrollHeight - $('#conversation').scrollTop - $('#conversation').clientHeight < 140; answer += content; setAnswer(bubble, answer); bubble.classList.remove('typing'); if (nearBottom) scrollDown(); }
    }
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const lines = buffer.split('\n'); buffer = lines.pop();
      for (const line of lines) parseLine(line.replace(/\r$/, ''));
      if (done) { if (buffer) parseLine(buffer); break; }
    }
    if (!completed) throw new Error('응답 연결이 끊어졌습니다. 다시 질문해 주세요.');
    if (!answer) throw new Error('답변이 비어 있습니다. 다시 질문해 주세요.');
  } catch (error) {
    if (error.name === 'AbortError') { if (!answer) bubble.textContent = '답변 생성을 중지했습니다.'; }
    else { row.classList.add('error'); bubble.textContent = (answer ? answer + '\n\n' : '') + error.message; }
  } finally {
    bubble.classList.remove('typing');
    if (answer) { chat.messages.push({ role: 'assistant', content: answer, sources }); addCopy(row, bubble); }
    persist(); busy = false; controller = null; updateInput(); $('#prompt').focus();
  }
}
$('#prompt').addEventListener('paste', (event) => {
  const files = [...(event.clipboardData?.items || [])]
    .filter(item => item.kind === 'file' && item.type.startsWith('image/'))
    .map(item => item.getAsFile());
  if (!files.length) return;
  event.preventDefault();   // 이미지가 텍스트로 끼어드는 것을 막습니다.
  addImages(files).then(updateInput);
});
$('#composer').addEventListener('dragover', (event) => { event.preventDefault(); $('#composer').classList.add('drop'); });
$('#composer').addEventListener('dragleave', () => $('#composer').classList.remove('drop'));
$('#composer').addEventListener('drop', (event) => {
  event.preventDefault(); $('#composer').classList.remove('drop');
  addImages(event.dataTransfer.files).then(updateInput);
});
$('#attach').addEventListener('change', (event) => { addImages(event.target.files).then(updateInput); event.target.value = ''; });
$('#composer').addEventListener('submit', event => { event.preventDefault(); if (busy) controller?.abort(); else submit($('#prompt').value); });
$('#prompt').addEventListener('input', updateInput);
$('#prompt').addEventListener('keydown', event => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); if (!busy) submit($('#prompt').value); } });
$('#new-chat').onclick = newChat;
$('#new-chat-mobile').onclick = newChat;
$('#menu').onclick = () => document.body.classList.toggle('menu-open');
$('#shade').onclick = () => document.body.classList.remove('menu-open');
document.addEventListener('keydown', event => { if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') { event.preventDefault(); newChat(); } if (event.key === 'Escape') document.body.classList.remove('menu-open'); });
document.querySelectorAll('[data-prompt]').forEach(button => button.onclick = () => submit(button.dataset.prompt));
render(); updateInput();
