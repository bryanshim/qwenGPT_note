// 답변에 쓰이는 범위의 마크다운만 그립니다. 표, 제목, 목록, 코드, 강조, 링크.
// 외부 라이브러리를 쓰지 않으므로 입력은 반드시 먼저 이스케이프합니다.
const mdEscape = (text) => text.replace(/[&<>"']/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
));

function mdInline(text) {
  return text
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*\*([^*]+)\*\*\*/g, '<strong><em>$1</em></strong>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?]|$)/g, '$1<em>$2</em>')
    .replace(/~~([^~]+)~~/g, '<del>$1</del>')
    // 링크는 http(s)만 허용합니다. javascript: 같은 스킴을 막기 위해서입니다.
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
}

const mdCells = (line) => line.trim().replace(/^\||\|$/g, '').split('|').map((cell) => cell.trim());
// 파이프와 공백만 있는 줄은 내용이 없는 줄입니다.
const mdHasCells = (line) => line.includes('|') && /[^|\s]/.test(line);
// 구분선: 파이프와 하이픈(정렬 콜론 포함)으로만 이루어진 줄
const mdIsSeparator = (line) => /\|/.test(line || '') && /^[\s|:-]*-[\s|:-]*$/.test(line || '');
// 빈 줄을 건너뛰고 다음 내용 줄의 번호를 돌려줍니다.
function mdSkipTo(lines, index) {
  while (index < lines.length && !lines[index].trim()) index += 1;
  return index;
}
const mdNextLine = (lines, index) => lines[mdSkipTo(lines, index)] || '';

function renderMarkdown(source) {
  const lines = mdEscape(source).split('\n');
  const html = [];
  let index = 0;

  while (index < lines.length) {
    const line = lines[index];

    if (!line.trim()) { index += 1; continue; }

    // ``` 코드 블록
    if (/^\s*```/.test(line)) {
      const body = [];
      index += 1;
      while (index < lines.length && !/^\s*```/.test(lines[index])) { body.push(lines[index]); index += 1; }
      index += 1;
      html.push(`<pre><code>${body.join('\n')}</code></pre>`);
      continue;
    }

    // | 표 | — 다음 줄이 구분선이면 표로 봅니다. 바깥 파이프가 빠지거나
    // 행 사이에 파이프만 있는 줄이 끼어도 끊기지 않게 합니다.
    if (mdHasCells(line) && mdIsSeparator(mdNextLine(lines, index + 1))) {
      const head = mdCells(line);
      index = mdSkipTo(lines, index + 1) + 1;
      const rows = [];
      while (index < lines.length && lines[index].includes('|')) {
        if (mdHasCells(lines[index])) rows.push(mdCells(lines[index]));
        index += 1;  // 파이프만 있는 줄은 건너뜁니다.
      }
      const headHtml = head.map((cell) => `<th>${mdInline(cell)}</th>`).join('');
      const bodyHtml = rows.map((row) => `<tr>${head.map((_, i) => `<td>${mdInline(row[i] || '')}</td>`).join('')}</tr>`).join('');
      html.push(`<div class="table-scroll"><table><thead><tr>${headHtml}</tr></thead><tbody>${bodyHtml}</tbody></table></div>`);
      continue;
    }

    // # 제목
    const heading = line.match(/^\s*(#{1,4})\s+(.*)$/);
    if (heading) {
      const level = Math.min(heading[1].length + 2, 6);
      html.push(`<h${level}>${mdInline(heading[2])}</h${level}>`);
      index += 1;
      continue;
    }

    // --- 구분선
    if (/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/.test(line)) { html.push('<hr>'); index += 1; continue; }

    // > 인용 — 이스케이프를 먼저 하므로 '&gt;'로 들어옵니다.
    if (/^\s*&gt;\s?/.test(line)) {
      const body = [];
      while (index < lines.length && /^\s*&gt;\s?/.test(lines[index])) { body.push(lines[index].replace(/^\s*&gt;\s?/, '')); index += 1; }
      html.push(`<blockquote>${mdInline(body.join('<br>'))}</blockquote>`);
      continue;
    }

    // - 목록 / 1. 목록
    if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) {
      const ordered = /^\s*\d+[.)]\s+/.test(line);
      const items = [];
      while (index < lines.length && /^\s*([-*+]|\d+[.)])\s+/.test(lines[index])) {
        const text = [lines[index].replace(/^\s*([-*+]|\d+[.)])\s+/, '')];
        index += 1;
        // 들여쓴 이어쓰기 줄은 같은 항목에 붙입니다.
        while (index < lines.length && /^\s{2,}\S/.test(lines[index]) && !/^\s*([-*+]|\d+[.)])\s+/.test(lines[index])) {
          text.push(lines[index].trim());
          index += 1;
        }
        items.push(`<li>${mdInline(text.join(' '))}</li>`);
      }
      html.push(ordered ? `<ol>${items.join('')}</ol>` : `<ul>${items.join('')}</ul>`);
      continue;
    }

    // 문단
    const paragraph = [];
    while (index < lines.length && lines[index].trim()
           && !/^\s*(#{1,4}\s|[-*+]\s|\d+[.)]\s|&gt;|```)/.test(lines[index])) {
      paragraph.push(lines[index].trim());
      index += 1;
    }
    if (paragraph.length) html.push(`<p>${mdInline(paragraph.join('<br>'))}</p>`);
    else index += 1;
  }

  return html.join('');
}
