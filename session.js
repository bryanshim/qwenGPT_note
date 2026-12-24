// 로그인 사용자 표시와 권한별 메뉴. 서버가 페이지에 심어 준 window.QWEN_SESSION 을 씁니다.
(() => {
  const session = window.QWEN_SESSION || { auth: false, login_id: '', role: 'admin' };
  // 화면에 보이는 AI 이름을 실제 모델에서 정합니다(gemma4:12b → Gemma, qwen3:14b → Qwen).
  const familyMatch = (session.model || 'gemma').split(':')[0].match(/^([a-z]+)(\d+(?:\.\d+)?)?/i) || [, 'gemma'];
  const name = familyMatch[1].charAt(0).toUpperCase() + familyMatch[1].slice(1);
  // 받침 여부로 조사를 고릅니다(Qwen과 / Gemma와). 영문 끝 자음이면 받침이 있다고 봅니다.
  const batchim = /[bcdgklmnpqrtx]$/i.test(name);
  window.MODEL_NAME = name;
  window.modelNameWith = pair => name + pair.split('/')[batchim ? 0 : 1];
  const apply = () => {
    if (!session.auth) document.querySelectorAll('.auth-only').forEach(el => el.remove());
    if (session.role !== 'admin') document.querySelectorAll('.admin-only').forEach(el => el.remove());
    // 상단 배지에 실제로 쓰는 모델 크기를 보여 줍니다(예: qwen3:14b → 14B).
    const badge = document.getElementById('model-badge');
    if (badge && session.model) {
      const [, tag = ''] = session.model.split(':');
      const size = (tag.match(/(\d+(?:\.\d+)?)b/i) || [])[1];
      if (size) badge.textContent = size + 'B' + (/instruct/i.test(tag) ? ' Instruct' : '');
    }
    // 상단 모델 이름도 실제 모델로 보여 줍니다(예: gemma4:12b → Gemma 4, qwen3:14b → Qwen 3).
    const title = document.getElementById('model-name');
    if (title && session.model) title.firstChild.textContent = name + (familyMatch[2] ? ' ' + familyMatch[2] : '') + ' ';
    document.querySelectorAll('.brand-name').forEach(el => { el.textContent = name.toLowerCase(); });
    document.querySelectorAll('[data-model-name]').forEach(el => {
      el.textContent = el.dataset.josa ? window.modelNameWith(el.dataset.josa) : name;
    });
    document.title = document.title.replace(/Qwen|Gemma/g, name);
    setupMobileMenu();
    if (session.auth && session.login_id) {
      const name = document.getElementById('user-name');
      const role = document.getElementById('user-role');
      const avatar = document.getElementById('user-avatar');
      if (name) name.textContent = session.login_id;
      if (role) role.textContent = session.role === 'admin' ? '관리자' : '사용자';
      if (avatar) avatar.textContent = session.login_id.slice(0, 1).toUpperCase();
    }
  };
  // 휴대폰에서는 왼쪽 메뉴가 기본으로 접혀 있고 ☰ 로 엽니다. 닫기 버튼·바깥 누르기·메뉴 이동·왼쪽으로 밀기로 닫습니다.
  function setupMobileMenu() {
    const body = document.body;
    const sidebar = document.getElementById('sidebar');
    if (!sidebar) return;
    const close = () => body.classList.remove('menu-open');
    sidebar.querySelectorAll('.sidebar-close, a').forEach(el => el.addEventListener('click', close));
    let startX = null, startY = null;
    sidebar.addEventListener('touchstart', event => { startX = event.touches[0].clientX; startY = event.touches[0].clientY; }, { passive: true });
    sidebar.addEventListener('touchend', event => {
      if (startX === null) return;
      const dx = event.changedTouches[0].clientX - startX, dy = event.changedTouches[0].clientY - startY;
      if (dx < -60 && Math.abs(dx) > Math.abs(dy) * 1.5) close();
      startX = null;
    }, { passive: true });
    // 메뉴를 연 채 화면을 넓히면(가로 전환 등) 어두운 덮개가 남지 않게 닫습니다.
    window.matchMedia('(min-width: 761px)').addEventListener('change', event => { if (event.matches) close(); });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', apply); else apply();

  // 세션이 만료되면 API가 401을 돌려줍니다. 그때는 로그인 화면으로 보냅니다.
  const originalFetch = window.fetch.bind(window);
  window.fetch = async (...args) => {
    const response = await originalFetch(...args);
    if (response.status === 401 && session.auth) window.location.href = '/login';
    return response;
  };
})();
