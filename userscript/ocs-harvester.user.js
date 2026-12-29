// ==UserScript==
// @name         自建题库采题助手（OCS 题库配套）
// @namespace    http://localhost/ocs-qa
// @version      0.3.5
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

  // ---------- 冗余字段清理（0.3.1） ----------
  // 自定义规则文本格式：每行 "正则 => 替换内容"（支持 /正则/g 或裸正则）
  function parseCustomRules(text) {
    const out = [];
    (text || '').split('\n').forEach((line) => {
      line = line.trim();
      if (!line || line.startsWith('//')) return;
      const parts = line.split(/\s*=>\s*/);
      if (!parts.length || !parts[0]) return;
      const pat = parts[0];
      const rep = parts[1] !== undefined ? parts[1] : '';
      try {
        let re;
        const m = pat.match(/^\/(.*)\/([gimsuy]*)$/);
        if (m) re = new RegExp(m[1], m[2].includes('g') ? m[2] : m[2] + 'g');
        else re = new RegExp(pat, 'g');
        out.push(re, rep);
      } catch (e) { /* 跳过无效正则 */ }
    });
    return out;
  }

  function applyCustomRules(str, rules) {
    let s = str;
    if (!rules || !rules.length) return s;
    for (let i = 0; i < rules.length; i += 2) {
      try { s = s.replace(rules[i], rules[i + 1]); } catch (e) { /* ignore */ }
    }
    return s;
  }

  function cleanOneLine(s) {
    return (s || '').replace(/\u00a0/g, ' ').replace(/[ \t]+/g, ' ').trim();
  }

  // 题目去冗余
  function cleanTitleField(text, rules) {
    let s = String(text || '');
    // 去掉包裹式题型标签
    s = s.replace(/【\s*(单选题?|多选题?|判断题?|填空题?|是非题?|选择题?|简答题?|论述题?|计算题?)\s*】\s*/g, '');
    s = s.replace(/[（(]\s*(单选题?|多选题?|判断题?|填空题?|是非题?)\s*[)）]\s*/g, '');
    // 去题号前缀：1. 、 1） 、 (1) 、 第12题
    s = s.replace(/^\s*第\s*\d+\s*题\s*[:：.、]?\s*/, '');
    s = s.replace(/^\s*\(?\d+\s*[.、)）]\s*/, '');
    // 字段标签前缀
    s = s.replace(/^\s*(题干|题目|问题|试题内容)\s*[:：]\s*/, '');
    // 尾部元信息（分值/难度/得分/来源等括号尾巴）
    s = s.replace(/[（(\s]*(?:分值|分数|难度|得分|满分|本题分值|本题分数|来源|出处)\s*[:：]?\s*[0-9.一两二三四五六七八九十易中难高低\-~～]+\s*(?:分|％|%)?\s*[)）]?\s*$/g, '');
    s = s.replace(/[（(\s]*(?:本题)?得分\s*[:：]\s*[0-9.]+\s*分?\s*[)）]?\s*$/g, '');
    s = s.replace(/[（(\s]*\d+(?:\.\d+)?\s*分\s*[)）]?\s*$/g, '');
    // 自定义规则
    s = applyCustomRules(s, rules);
    // 合并空白
    return s.split('\n').map(cleanOneLine).filter(Boolean).join(' ').replace(/\s{2,}/g, ' ').trim();
  }

  // 选项去冗余
  function cleanOptionLine(text, rules) {
    let s = String(text || '').trim();
    // 选中状态标记（✔ ✓ ☑ ■ ● 或【已选】等）
    s = s.replace(/^(?:[✔✓☑■●✅]|\[x\]|【已选】|\(已选\))\s*/i, '');
    s = s.replace(/\s*(?:[✔✓☑✅])\s*$/, '');
    // 字母序号前缀：A. A、 A) （A） (A) A: A． 全角Ａ
    s = s.replace(/^[（(［\[]?\s*[A-Za-z]\s*[)）］\]]?\s*[.、:：．]\s*/, '');
    s = s.replace(/^[（(［\[]\s*[A-Za-z]\s*[)）］\]]\s*/, '');
    // 序号前缀（数字选项）：1. xxx（仅当确实是序号时，避免误伤数字答案如"3.14"）
    s = s.replace(/^\d+\s*[、）)]\s*/, '');
    // 行尾标记（如"（正确答案）"）
    s = s.replace(/\s*[（(](?:正确答案|答案|对|错)[)）]\s*$/g, '');
    s = applyCustomRules(s, rules);
    return cleanOneLine(s);
  }

  // 答案去冗余
  function cleanAnswerField(text, rules, qtype) {
    let s = String(text || '');
    // 字段前缀（可多次嵌套：如 "正确答案：答案：A"）
    for (let i = 0; i < 3; i++) {
      s = s.replace(/^\s*(?:正确答案|标准答案|参考答案|答案|我的答案|学生答案|您的答案)\s*[:：是]?\s*/i, '');
    }
    // 去掉“（你的答案：…）/（正确率：…）/（2分）/（全对）”等括号附注
    s = s.replace(/[（(]\s*(?:你(?:的)?答案|我的答案|学生答案|答案解析|解析|正确率|得分|分值|全对|部分对|答对|错误)\s*[:：]?[^)）]*[)）]/g, '');
    s = s.replace(/\s*(?:答对了|答错了|回答正确|回答错误|完全正确|部分正确)\s*$/g, '');
    // 去掉“答案解析”之后的整段
    s = s.replace(/\s*(?:解析|答案解析)\s*[:：][\s\S]*$/g, '');
    // 分隔符规范化（按题型避免误伤 TCP/IP、除号等）
    if (qtype === 'multiple') {
      s = s.replace(/\s*[，,、；;|]\s*/g, ' # ').replace(/\s+\/\s+/g, ' # ');
    } else if (qtype === 'completion') {
      s = s.replace(/\s*[；;]\s*/g, ' # ');
    } else {
      // 单选/判断：只在以 # 分隔时清理 # 周围空白
      s = s.replace(/\s*#\s*/g, '#');
    }
    s = applyCustomRules(s, rules);
    if (s.includes('#')) s = s.split('#').map(x => cleanOneLine(x)).filter(Boolean).join('#');
    return cleanOneLine(s);
  }

  // 判断题答案 -> 固定输出 "对" 或 "错"（兼容 OCS 内置对/错词库精确匹配）
  function normalizeJudgementText(raw, options) {
    const opts = (options || []).map(o => String(o || '').replace(/^\s*[（(]?\s*[A-B]\s*[)）.、:：]\s*/, '').trim());
    let s = String(raw == null ? '' : raw).trim();
    // 字母 A/B -> 映射到对应位置选项文本再判
    const mLetter = s.match(/^([A-B])(?:\s*[.、:：]\s*(.*))?$/i);
    if (mLetter && opts.length >= 2) {
      const idx = mLetter[1].toUpperCase() === 'A' ? 0 : 1;
      if (mLetter[2] && mLetter[2].trim()) s = mLetter[2].trim();
      else s = opts[idx] || (mLetter[1].toUpperCase() === 'A' ? '对' : '错');
    } else if (/^[A-B]$/i.test(s)) {
      s = s.toUpperCase() === 'A' ? '对' : '错';
    }
    const clean = s.replace(/[\s，,。.、:：;；"'‘’“”()（）\[\]【】]/g, '').toLowerCase();
    if (['错','错误','否','非','不对','不正确','错的','false','f','no','0','×','x'].includes(clean)) return '错';
    if (['对','正确','是','确定','对的','是的','正确的','true','t','yes','1','√'].includes(clean)) return '对';
    // 长句兜底（先反后正）
    const short = s.slice(0, 12);
    if (/错|不对|错误|不正|非|×/.test(short)) return '错';
    if (/对|正确|是|√/.test(short)) return '对';
    return s;
  }

  // 字母答案 -> 选项文本（抗选项乱序）：采题时按当前页选项顺序把 "BD" / "B#D" / "B" 翻译成选项原文
  function mapLetterAnswer(answer, options, qtype) {
    if (qtype === 'judgement') return normalizeJudgementText(answer, options); // 判断题统一输出 对/错，绝不存 A/B
    const opts = (options || []).map(o => String(o || '').replace(/^\s*[（(]?\s*[A-H]\s*[)）.、:：]\s*/, '').trim()).filter(Boolean);
    if (opts.length < 2) return answer; // 选项不足（如填空）不转
    const s = String(answer || '').trim();
    let letters = [];
    if (/^[A-H](\s*#\s*[A-H])+$/.test(s)) letters = s.split('#').map(x => x.trim());
    else if (qtype === 'multiple' && /^[A-H]{2,8}$/.test(s)) letters = s.split('');
    else if (/^[A-H]$/.test(s)) letters = [s];
    else return answer; // 已是文本答案或非标准字母格式，保持原样

    const mapped = [];
    for (const l of letters) {
      const idx = l.charCodeAt(0) - 65;
      if (idx < 0 || idx >= opts.length) return answer; // 越界则不转，保底原样
      mapped.push(opts[idx]);
    }
    // 去重保持顺序
    const uniq = [...new Set(mapped)];
    return qtype === 'multiple' || uniq.length > 1 ? uniq.join('#') : uniq[0];
  }

  function getCleanRulesText() {
    return GM_getValue('ocs_clean_rules_title', '') + '\n---\n' + GM_getValue('ocs_clean_rules_opts', '') + '\n---\n' + GM_getValue('ocs_clean_rules_ans', '');
  }

  function cleanItem(item, custom) {
    const rules = custom || getCustomRules();
    const before = JSON.stringify(item);
    const opts = (item.options || []).map(o => cleanOptionLine(o, rules.opts)).filter(Boolean);
    const cleanAns = cleanAnswerField(item.answer, rules.ans, item.type);
    const out = {
      ...item,
      title: cleanTitleField(item.title, rules.title),
      options: opts,
      answer: mapLetterAnswer(cleanAns, opts, item.type),
    };
    return { item: out, changed: JSON.stringify(out) !== before };
  }

  function getCustomRules() {
    return {
      title: parseCustomRules(GM_getValue('ocs_clean_rules_title', '')),
      opts: parseCustomRules(GM_getValue('ocs_clean_rules_opts', '')),
      ans: parseCustomRules(GM_getValue('ocs_clean_rules_ans', '')),
    };
  }

  // ---------- 智能预提取 ----------
  function cleanText(t) { return (t || '').replace(/\s+/g, ' ').trim(); }

  // 常见题型关键词
  function detectType(text, opts) {
    if (/【\s*多选|【\s*多选题|（多选|\(多选|多选题[:：]/.test(text)) return 'multiple';
    if (/【\s*判断|【\s*判断题|判断题[:：]|【\s*是非/.test(text)) return 'judgement';
    if (/【\s*填空|【\s*填空题|填空题[:：]/.test(text)) return 'completion';
    if (/【\s*单选|【\s*单选题|（单选|\(单选|单选题[:：]/.test(text)) return 'single';
    // 判断题判定：2 个选项且是对错性质，或原文含明确判断标记；>=3 个普通文本选项绝不判为判断题
    if (opts.length === 2 && opts.every(o => /^(正确|错误|对|错|√|×)(?:$|[.、:：\s])/i.test(o.replace(/^\s*[A-B][.、]\s*/, '')))) return 'judgement';
    if (opts.length >= 3) return 'single';
    return opts.length === 2 ? 'single' : 'completion';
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
      answer = normalizeJudgementText(answer, options);
    }
    if (type === 'judgement' && answer !== '对' && answer !== '错' && options.length !== 2) {
      // 选项与判断无关且不是标准对/错选项 -> 改判为单选
      return { title: cleanText(title), type: 'single', options, answer: cleanText(answer) };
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
        <div style="margin-bottom:8px;padding:6px 8px;background:#131a28;border:1px solid #2a3850;border-radius:6px">
          <button id="ocs-h-clean-all" style="background:#ffb020;color:#111;border:0;padding:4px 9px;border-radius:5px;cursor:pointer;font-weight:700">🧹 全部去冗余</button>
          <button id="ocs-h-undo" style="background:#1e2a3e;color:#dce5f5;border:1px solid #2a3850;padding:4px 8px;border-radius:5px;cursor:pointer;margin-left:4px">↶ 撤销</button>
          <label style="color:#8fa3c4;margin-left:8px;font-size:12px"><input type="checkbox" id="ocs-h-auto-clean" checked /> 提交前自动去冗余</label>
          <div style="margin-top:5px;cursor:pointer;color:#4f8cff;font-size:12px" id="ocs-h-rules-toggle">⚙ 自定义去冗余规则（可选）</div>
          <div id="ocs-h-rules" style="display:none;margin-top:5px;color:#8fa3c4;font-size:11px">
            <div>格式：每行一条 <code>正则 =&gt; 替换为</code>，作用于对应字段。</div>
            <div style="margin-top:3px">题目规则：</div>
            <textarea id="ocs-h-rule-title" rows="2" placeholder="例：\\[来源[^\\]]*\\]\\s*=> " style="width:100%;box-sizing:border-box;background:#171f2f;color:#dce5f5;border:1px solid #2a3850"></textarea>
            <div style="margin-top:3px">选项规则：</div>
            <textarea id="ocs-h-rule-opts" rows="2" style="width:100%;box-sizing:border-box;background:#171f2f;color:#dce5f5;border:1px solid #2a3850"></textarea>
            <div style="margin-top:3px">答案规则：</div>
            <textarea id="ocs-h-rule-ans" rows="2" placeholder="例：\\s*（仅供参考）=> " style="width:100%;box-sizing:border-box;background:#171f2f;color:#dce5f5;border:1px solid #2a3850"></textarea>
          </div>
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
    const undoStack = [];

    function pushUndo() {
      undoStack.push(JSON.stringify(items));
      if (undoStack.length > 20) undoStack.shift();
    }

    // 自定义规则存储回填
    root.querySelector('#ocs-h-rule-title').value = GM_getValue('ocs_clean_rules_title', '');
    root.querySelector('#ocs-h-rule-opts').value = GM_getValue('ocs_clean_rules_opts', '');
    root.querySelector('#ocs-h-rule-ans').value = GM_getValue('ocs_clean_rules_ans', '');
    const saveRules = () => {
      GM_setValue('ocs_clean_rules_title', root.querySelector('#ocs-h-rule-title').value);
      GM_setValue('ocs_clean_rules_opts', root.querySelector('#ocs-h-rule-opts').value);
      GM_setValue('ocs_clean_rules_ans', root.querySelector('#ocs-h-rule-ans').value);
    };
    root.querySelector('#ocs-h-rule-title').oninput = saveRules;
    root.querySelector('#ocs-h-rule-opts').oninput = saveRules;
    root.querySelector('#ocs-h-rule-ans').oninput = saveRules;
    root.querySelector('#ocs-h-rules-toggle').onclick = () => {
      const box = root.querySelector('#ocs-h-rules');
      box.style.display = box.style.display === 'none' ? 'block' : 'none';
    };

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
            <span style="cursor:pointer;color:#ffb020;font-size:12px;margin-right:8px" data-clean="1">去冗余</span><span style="cursor:pointer;color:#ff5c6c;font-size:12px" data-del="1">删除</span>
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
        card.querySelector('[data-clean]').onclick = () => {
          pushUndo();
          const r = cleanItem(items[i]);
          items[i] = r.item;
          renderItems();
          msgEl.textContent = r.changed ? '✓ 该题冗余已清理' : '未发现需要清理的冗余字段';
        };
        card.querySelector('[data-submit]').onclick = () => {
          const useClean = root.querySelector('#ocs-h-auto-clean').checked;
          const arr = useClean ? [cleanItem(items[i]).item] : [items[i]];
          submitItems(arr, msgEl);
        };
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
      items = smartExtract().map(it => cleanItem(it).item);
      renderItems();
      msgEl.textContent = items.length ? `预提取到 ${items.length} 题（已自动去冗余），请核对后提交。` : '未自动识别到，可试「LLM 辅助提取」或手动添加。';
      if (!items.length) { items.push({ title: '', type: 'single', options: [], answer: '' }); renderItems(); }
    };

    root.querySelector('#ocs-h-llm').onclick = async () => {
      const c = { base: root.querySelector('#ocs-h-base').value.trim(), token: root.querySelector('#ocs-h-token').value.trim() };
      msgEl.textContent = '正在调用大模型分析本页（可能需 10~60 秒）…';
      try {
        const r = await postJson(c.base, '/api/ingest/extract', c.token, { page_text: document.body.innerText });
        if (r.status === 200 && r.data.ok) {
          items = (r.data.items || []).map(x => {
            const it = { ...x, options: Array.isArray(x.options) ? x.options : (x.options ? String(x.options).split('\n') : []) };
            return cleanItem(it).item;
          });
          renderItems();
          msgEl.textContent = `LLM 提取到 ${items.length} 题（已自动去冗余），请核对后提交。`;
        } else msgEl.textContent = '提取失败: ' + JSON.stringify(r.data).slice(0, 150);
      } catch (e) { msgEl.textContent = e.message; }
    };

    root.querySelector('#ocs-h-submit-all').onclick = () => {
      const arr = root.querySelector('#ocs-h-auto-clean').checked ? items.map(it => cleanItem(it).item) : items.slice();
      submitItems(arr, msgEl);
    };

    root.querySelector('#ocs-h-clean-all').onclick = () => {
      if (!items.length) { msgEl.textContent = '请先提取题目'; return; }
      pushUndo();
      let changedCount = 0;
      items = items.map(it => { const r = cleanItem(it); if (r.changed) changedCount++; return r.item; });
      renderItems();
      msgEl.textContent = changedCount ? `✓ 已清理 ${changedCount} 道题的冗余字段（可点「撤销」恢复）` : '所有题目均未发现需要清理的冗余字段';
    };

    root.querySelector('#ocs-h-undo').onclick = () => {
      if (!undoStack.length) { msgEl.textContent = '没有可撤销的操作'; return; }
      items = JSON.parse(undoStack.pop());
      renderItems();
      msgEl.textContent = '↶ 已撤销上次清理';
    };
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', createPanel);
  else createPanel();
})();
