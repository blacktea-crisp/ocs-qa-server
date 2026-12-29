// ==UserScript==
// @name         自建题库采题助手（OCS 题库配套）
// @namespace    http://localhost/ocs-qa
// @version      0.3.0
// @description  在作业/考试交卷后的答案页一键预提取题目与正确答案，预览确认后采入自建题库（采入即为可信答案）。
// @match        *://*/*
// @grant        GM_xmlhttpRequest
// @grant        GM_setValue
// @grant        GM_getValue
// @connect      127.0.0.1
// @connect      localhost
// ==/UserScript==

(function () {
  'use strict';

  // 默认后端地址与 Token（可在面板里修改，保存在 GM 存储）
  const getCfg = () => ({
    base: GM_getValue('ocs_ingest_base', 'http://127.0.0.1:8000'),
    token: GM_getValue('ocs_ingest_token', 'changeme'),
  });

  // ---------- HTTP ----------
  function postJson(base, path, token, body) {
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method: 'POST',
        url: base.replace(/\/$/, '') + path,
        headers: { 'Content-Type': 'application/json', 'X-Admin-Token': token },
        data: JSON.stringify(body),
        timeout: 90000,
        onload: (r) => {
          try { resolve({ status: r.status, data: JSON.parse(r.responseText) }); }
          catch (e) { reject(new Error('响应解析失败: ' + r.responseText.slice(0, 200))); }
        },
        onerror: (e) => reject(new Error('网络错误（请确认后端地址与 @connect）')),
        ontimeout: () => reject(new Error('请求超时')),
      });
    });
  }

  // ---------- 智能预提取 ----------
  function cleanText(t) { return (t || '').replace(/\s+/g, ' ').trim(); }

  // 常见题型关键词
  function detectType(text, opts) {
    if (/【\s*多选|【\s*多选题|（多选|\(多选|多选题[:：]/.test(text)) return 'multiple';
    if (/【\s*判断|【\s*判断题|判断题[:：]|【\s*是非/.test(text)) return 'judgement';
    if (/【\s*填空|【\s*填空题|填空题[:：]/.test(text)) return 'completion';
    if (/【\s*单选|【\s*单选题|（单选|\(单选|单选题[:：]/.test(text)) return 'single';
    if (opts.length === 2 && opts.every(o => /^(正确|错误|对|错|√|×|A|B)[.、:：\s]?/.test(o))) return 'judgement';
    return opts.length >= 2 ? 'single' : 'completion';
  }

  // 从文本块里解析「题目 + 选项 + 正确答案」
  function parseBlock(text) {
    const raw = (text || '').replace(/\r/g, '');
    // 找"正确答案/标准答案/答案"行
    const ansMatch = raw.match(/(?:正确答案|标准答案|参考答案|答案)\s*[:：]?\s*([^\n]+)/);
    let answer = ansMatch ? ansMatch[1].trim() : '';
    // 题干：到第一个选项或"答案"前的文本；去掉序号与题型前缀
    let title = raw.split(/(?:正确答案|标准答案|参考答案|答案)\s*[:：]?/)[0];
    const lines = title.split('\n').map(s => s.trim()).filter(Boolean);
    const optLines = [];
    const titleLines = [];
    const optRe = /^[（(]?([A-H])[)）.、:：\s]\s*(.*)$/;
    let inOpts = false;
    for (const l of lines) {
      if (optRe.test(l)) { optLines.push(l); inOpts = true; }
      else if (inOpts) {
        // 选项换行续接：拼到上一个选项
        optLines[optLines.length - 1] += ' ' + l;
      } else titleLines.push(l);
    }
    title = titleLines.join(' ')
      .replace(/^【[^】]{1,12}】\s*/, '')
      .replace(/^\d+[.、)）]\s*/, '')
      .replace(/^[（(]\s*(单选题|多选题|判断题|填空题|单选|多选|判断|填空)\s*[)）]\s*/, '')
      .trim();
    // 若标题里含 A. xxx B. xxx 在同一行，二次按字母切分
    if (optLines.length === 0 && /[A-D][.、]\s*\S+.*[A-D][.、]\s*\S+/.test(title)) {
      const parts = title.split(/\s+(?=[A-D][.、]\s*)/);
      for (let i = 1; i < parts.length; i++) optLines.push(parts[i]);
      title = parts[0];
    }
    const options = optLines.map(l => {
      const m = l.match(optRe);
      return m ? (m[1] + '. ' + m[2]).trim() : l.trim();
    });
    // 判断题答案归一
    const type = detectType(raw, options);
    if (type === 'judgement') {
      if (/正确|^对$|^是$|√|true/i.test(answer)) answer = '正确';
      else if (/错误|^错$|^否$|×|false/i.test(answer)) answer = '错误';
    }
    if (type === 'completion' && answer && !answer.includes('#') && /[；;|]/.test(answer)) {
      answer = answer.split(/[；;|]/).map(s => s.trim()).filter(Boolean).join('#');
    }
    return { title: cleanText(title), type, options, answer: cleanText(answer) };
  }

  function smartExtract() {
    const results = [];
    const seen = new Set();
    // 优先常见的题目容器选择器
    const selectors = [
      '.questionLi', '.question-item', '.questionItem', '.subject-item', '.subjectItem',
      '.qusetion-item', '.TiMu', '.question', '.test-item', '.exam-question',
      'div[class*="question"]', 'div[class*="subject"]', 'li[class*="question"]',
    ];
    for (const sel of selectors) {
      document.querySelectorAll(sel).forEach((el) => {
        if (el.offsetParent === null && el.getClientRects().length === 0) return; // 隐藏元素跳过
        const txt = el.innerText || '';
        if (txt.length < 8 || txt.length > 4000) return;
        if (!/(正确答案|标准答案|参考答案|答案\s*[:：])/.test(txt)) return;
        const item = parseBlock(txt);
        if (item.title && item.answer) {
          const k = item.title.slice(0, 40) + '|' + item.answer;
          if (!seen.has(k)) { seen.add(k); item._el = el; results.push(item); }
        }
      });
      if (results.length >= 3) break; // 某个选择器有效就用它
    }
    // 兜底：按"正确答案"文本块切分整页文本
    if (results.length === 0) {
      const full = document.body.innerText || '';
      const chunks = full.split(/\n(?=\d+[.、]\s*|【[^】]{1,12}】)/);
      for (const c of chunks) {
        if (!/(正确答案|标准答案|参考答案)/.test(c)) continue;
        const item = parseBlock(c);
        if (item.title && item.answer) {
          const k = item.title.slice(0, 40);
          if (!seen.has(k)) { seen.add(k); results.push(item); }
        }
      }
    }
    return results;
  }

  // ---------- 面板 UI ----------
  function createPanel() {
    if (document.getElementById('ocs-harvest-root')) return;
    const root = document.createElement('div');
    root.id = 'ocs-harvest-root';
    root.innerHTML = `
      <div id="ocs-h-btn" style="position:fixed;right:18px;bottom:18px;z-index:2147483646;background:#4f8cff;color:#fff;padding:10px 14px;border-radius:22px;font:14px Microsoft YaHei,sans-serif;cursor:pointer;box-shadow:0 4px 14px rgba(0,0,0,.3)">📥 采题入库</div>
      <div id="ocs-h-panel" style="display:none;position:fixed;right:18px;bottom:70px;z-index:2147483647;width:460px;max-height:76vh;overflow:auto;background:#171f2f;color:#dce5f5;border:1px solid #2a3850;border-radius:10px;padding:12px;font:13px Microsoft YaHei,sans-serif;box-shadow:0 8px 30px rgba(0,0,0,.45)">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
          <b style="font-size:14px">📥 采题到自建题库（采入即为可信）</b>
          <span id="ocs-h-close" style="cursor:pointer;color:#8fa3c4">✖</span>
        </div>
        <div style="margin-bottom:8px;color:#8fa3c4">后端 <input id="ocs-h-base" style="width:170px;background:#1e2a3e;color:#dce5f5;border:1px solid #2a3850;padding:3px 5px" /> Token <input id="ocs-h-token" style="width:90px;background:#1e2a3e;color:#dce5f5;border:1px solid #2a3850;padding:3px 5px" /></div>
        <div style="margin-bottom:8px">
          <button id="ocs-h-extract" style="background:#4f8cff;color:#fff;border:0;padding:5px 9px;border-radius:5px;cursor:pointer">智能预提取本页</button>
          <button id="ocs-h-llm" style="background:#1e2a3e;color:#dce5f5;border:1px solid #2a3850;padding:5px 9px;border-radius:5px;cursor:pointer">LLM 辅助提取</button>
          <button id="ocs-h-submit-all" style="background:#35c07a;color:#fff;border:0;padding:5px 9px;border-radius:5px;cursor:pointer">全部提交入库</button>
        </div>
        <div id="ocs-h-msg" style="color:#8fa3c4;margin-bottom:8px">提示：先点「智能预提取」自动识别；不准可手改。</div>
        <div id="ocs-h-list"></div>
      </div>`;
    document.body.appendChild(root);

    const cfg = getCfg();
    root.querySelector('#ocs-h-base').value = cfg.base;
    root.querySelector('#ocs-h-token').value = cfg.token;
    root.querySelector('#ocs-h-base').onchange = (e) => GM_setValue('ocs_ingest_base', e.target.value);
    root.querySelector('#ocs-h-token').onchange = (e) => GM_setValue('ocs_ingest_token', e.target.value);
    root.querySelector('#ocs-h-btn').onclick = () => {
      const p = root.querySelector('#ocs-h-panel');
      p.style.display = p.style.display === 'none' ? 'block' : 'none';
    };
    root.querySelector('#ocs-h-close').onclick = () => (root.querySelector('#ocs-h-panel').style.display = 'none');

    const listEl = root.querySelector('#ocs-h-list');
    const msgEl = root.querySelector('#ocs-h-msg');
    let items = [];

    function renderItems() {
      listEl.innerHTML = '';
      items.forEach((it, i) => {
        const card = document.createElement('div');
        card.style.cssText = 'background:#1e2a3e;border:1px solid #2a3850;border-radius:7px;padding:8px;margin-bottom:8px';
        card.innerHTML = `
          <div style="display:flex;justify-content:space-between;gap:6px;margin-bottom:5px">
            <select data-f="type" style="background:#171f2f;color:#dce5f5;border:1px solid #2a3850">
              <option value="single">单选</option><option value="multiple">多选</option>
              <option value="judgement">判断</option><option value="completion">填空</option>
            </select>
            <span style="cursor:pointer;color:#ff5c6c;font-size:12px" data-del="1">删除</span>
          </div>
          <textarea data-f="title" rows="2" style="width:96%;box-sizing:border-box;background:#171f2f;color:#dce5f5;border:1px solid #2a3850;margin-bottom:4px"></textarea>
          <textarea data-f="options" rows="2" placeholder="选项（每行一个，可留空）" style="width:96%;box-sizing:border-box;background:#171f2f;color:#dce5f5;border:1px solid #2a3850;margin-bottom:4px"></textarea>
          <input data-f="answer" placeholder="正确答案（多选用 # 分隔）" style="width:96%;box-sizing:border-box;background:#171f2f;color:#dce5f5;border:1px solid #2a3850" />
          <button data-submit="1" style="margin-top:5px;background:#35c07a;color:#fff;border:0;padding:4px 8px;border-radius:4px;cursor:pointer">单独入库</button>`;
        const typeSel = card.querySelector('[data-f="type"]');
        typeSel.value = it.type || 'single';
        card.querySelector('[data-f="title"]').value = it.title || '';
        card.querySelector('[data-f="options"]').value = (it.options || []).join('\n');
        card.querySelector('[data-f="answer"]').value = it.answer || '';
        typeSel.onchange = () => (it.type = typeSel.value);
        card.querySelector('[data-f="title"]').oninput = (e) => (it.title = e.target.value);
        card.querySelector('[data-f="options"]').oninput = (e) => (it.options = e.target.value.split('\n').filter(s => s.trim()));
        card.querySelector('[data-f="answer"]').oninput = (e) => (it.answer = e.target.value);
        card.querySelector('[data-del]').onclick = () => { items.splice(i, 1); renderItems(); };
        card.querySelector('[data-submit]').onclick = () => submitItems([it], msgEl);
        listEl.appendChild(card);
      });
    }

    async function submitItems(arr, msgElRef) {
      if (!arr.length) return;
      const c = { base: root.querySelector('#ocs-h-base').value.trim(), token: root.querySelector('#ocs-h-token').value.trim() };
      try {
        msgElRef.textContent = `正在提交 ${arr.length} 题…`;
        const r = await postJson(c.base, '/api/ingest', c.token, arr);
        if (r.status === 200 && r.data && r.data.ok) {
          msgElRef.innerHTML = `<span style="color:#35c07a">✓ 成功入库 ${r.data.count} 题（已设为可信答案）</span>`;
        } else {
          msgElRef.innerHTML = `<span style="color:#ff5c6c">提交失败: ${JSON.stringify(r.data).slice(0, 120)}</span>`;
        }
      } catch (e) {
        msgElRef.innerHTML = `<span style="color:#ff5c6c">${e.message}</span>`;
      }
    }

    root.querySelector('#ocs-h-extract').onclick = () => {
      items = smartExtract();
      renderItems();
      msgEl.textContent = items.length ? `预提取到 ${items.length} 题，请核对后提交。` : '未自动识别到，可试「LLM 辅助提取」或手动添加。';
      if (!items.length) { items.push({ title: '', type: 'single', options: [], answer: '' }); renderItems(); }
    };

    root.querySelector('#ocs-h-llm').onclick = async () => {
      const c = { base: root.querySelector('#ocs-h-base').value.trim(), token: root.querySelector('#ocs-h-token').value.trim() };
      msgEl.textContent = '正在调用大模型分析本页（可能需 10~60 秒）…';
      try {
        const r = await postJson(c.base, '/api/ingest/extract', c.token, { page_text: document.body.innerText });
        if (r.status === 200 && r.data.ok) {
          items = (r.data.items || []).map(x => ({ ...x, options: Array.isArray(x.options) ? x.options : (x.options ? String(x.options).split('\n') : []) }));
          renderItems();
          msgEl.textContent = `LLM 提取到 ${items.length} 题，请核对后提交。`;
        } else msgEl.textContent = '提取失败: ' + JSON.stringify(r.data).slice(0, 150);
      } catch (e) { msgEl.textContent = e.message; }
    };

    root.querySelector('#ocs-h-submit-all').onclick = () => submitItems(items, msgEl);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', createPanel);
  else createPanel();
})();
