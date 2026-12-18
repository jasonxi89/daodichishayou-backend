'use strict'
const el = (id) => document.getElementById(id)
const state = { standard: '未审核', reviewed: '已审核', premium: '精品', draft: '仅草稿', hidden: '已停用' }
const source = {
  llm: 'AI 生成',
  editor: '管理员录入',
  builtin: '内置参考',
  scraped: '采集',
  original: '原方',
  unknown: '来源未核实',
}
const labels = {
  baseline: '原稿',
  approve: '发布',
  feature: '精品',
  restore: '恢复',
  disable: '停用',
  discard: '撤稿',
  draft: '编辑',
  generate: 'AI 草稿',
  suggest: '临时建议',
  backfill: '待核对补写',
}
const review = {
  success: '做成功了',
  wrong_steps: '步骤有问题',
  wrong_material: '食材不对',
  wrong_amount: '用量不合理',
  unsafe: '有安全疑问',
}
let key = '',
  data,
  page = 0,
  current,
  changed = false,
  timer,
  busy = false
const field = (name) => el('doc').elements.namedItem(name)
const node = (tag, text, cls = '') => {
  const child = document.createElement(tag)
  child.textContent = text
  child.className = cls
  return child
}
function tell(text) {
  clearTimeout(timer)
  const note = el('notice')
  const parent = el('editor').open ? el('editor') : document.body
  parent.append(note)
  note.hidden = false
  note.textContent = text
  timer = setTimeout(() => {
    note.hidden = true
  }, 4800)
}
function logout() {
  key = ''
  data = null
  current = null
  el('editor').close()
  for (const name of ['items', 'signals', 'stats', 'original', 'versions', 'alerts', 'popular', 'misses'])
    el(name).replaceChildren()
  el('doc').reset()
  el('access').hidden = false
  el('board').hidden = el('exit').hidden = true
}
async function request(path, body) {
  const res = await fetch('/api/kitchen/' + path, {
    method: body ? 'POST' : 'GET',
    cache: 'no-store',
    redirect: 'error',
    headers: { Authorization: 'Bearer ' + key, 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  })
  if (!res.ok) {
    if (res.status === 401 || (res.status === 503 && path.startsWith('dashboard'))) logout()
    const info = await res.json().catch(() => ({ detail: `服务暂不可用（HTTP ${res.status}）` }))
    throw Error(typeof info.detail === 'string' ? info.detail : '请核对菜名、每行字段和用量')
  }
  return res.json()
}
function work(fn) {
  return async (e) => {
    if (e) e.preventDefault()
    if (busy) return
    busy = true
    const buttons = document.querySelectorAll('button:not(:disabled), #days:not(:disabled)')
    buttons.forEach((b) => (b.disabled = true))
    try {
      await fn(e)
    } catch (err) {
      tell(err.message || '网络开小差，请重试')
    } finally {
      busy = false
      buttons.forEach((b) => (b.disabled = false))
      if (data) render()
    }
  }
}
function row(name, caption, tag, action, fn, bad = false) {
  const holder = node('div', '', 'record'),
    title = node('div', '')
  title.append(node('strong', name), node('br', ''), node('small', caption))
  holder.append(title, node('span', tag, 'pill ' + (bad ? 'bad' : 'good')))
  if (fn) {
    const btn = node('button', action)
    btn.onclick = work(fn)
    holder.append(btn)
  }
  return holder
}
function render() {
  const items = data.items
  const f = el('filter').value,
    q = el('search').value.trim().toLowerCase()
  const list = items.filter((v) => {
    const ok =
      f === 'issues'
        ? v.errors.length || v.warnings.length
        : f === 'draft'
          ? v.draft
          : f === 'amount'
            ? v.missing_amounts
            : f === 'unverified'
              ? v.state === 'standard'
              : !f || v.state === f
    return ok && (v.name.toLowerCase().includes(q) || String(v.id) === q)
  })
  page = Math.max(0, Math.min(page, Math.ceil(list.length / 20) - 1))
  const records = list.slice(page * 20, page * 20 + 20).map((v) => {
    const notes = [
      v.errors.join('、'),
      v.warnings.length ? '核对用料 ' + v.warnings.join('、') : '',
      v.missing_amounts ? '缺 ' + v.missing_amounts + ' 项用量' : '',
    ].filter(Boolean)
    return row(
      v.name,
      `#${v.id} · ${source[v.source]} · ${v.count} 步　${notes.join(' / ')}`,
      state[v.state] + (v.draft ? ' · 有草稿' : ''),
      '查看',
      () => openItem(v.id),
      v.errors.length || v.state === 'hidden'
    )
  })
  el('found').textContent = '共 ' + list.length + ' 条'
  el('items').replaceChildren(...(records.length ? records : [node('p', '没有符合条件的菜谱。')]))
  el('page').textContent = `第 ${page + 1} / ${Math.max(1, Math.ceil(list.length / 20))} 页`
  el('prev').disabled = page === 0
  el('next').disabled = (page + 1) * 20 >= list.length
}
function openTab(name) {
  for (const [id, section] of Object.entries({ browse: 'library', needs: 'demand', reports: 'feedback' })) {
    el(id).setAttribute('aria-pressed', name === id)
    el(section).hidden = name !== id
  }
}
async function refresh() {
  const result = await request('dashboard?days=' + el('days').value)
  if (!key) return
  data = result
  const items = data.items
  const stats = [
    ['库内总数', data.total],
    ['结构通过且可见', data.usable],
    ['已试做精品', items.filter((v) => v.state === 'premium').length],
    ['待处理草稿', items.filter((v) => v.draft).length],
    ['缺项或疑点', items.filter((v) => v.errors.length || v.warnings.length).length],
  ]
  el('stats').replaceChildren(
    ...stats.map(([label, n]) => {
      const box = node('div', '')
      box.append(node('small', label), node('b', n))
      return box
    })
  )
  for (const prop of ['popular', 'misses']) {
    const nodes = data[prop].map((v) =>
      row(v.name, '按菜名统计', v.count + ' 次', '查找或补录', () => {
        const norm = (n) => n.normalize('NFKC').replace(/\s+/g, '').toLowerCase()
        const found = items.find((i) => [i.name, ...i.aliases].some((n) => norm(n || '') === norm(v.name)))
        if (found) return openItem(found.id)
        showEditor(null, v.name)
      })
    )
    el(prop).replaceChildren(...(nodes.length ? nodes : [node('p', '暂无查询记录。')]))
  }
  const nodes = data.feedback.map((v) =>
    row(
      v.name,
      `#${v.id} · ${review[v.kind]}`,
      v.count + ' 次',
      '查看',
      v.id ? () => openItem(v.id) : null,
      v.kind !== 'success'
    )
  )
  el('signals').replaceChildren(...(nodes.length ? nodes : [node('p', '还没有人反馈。')]))
  el('policy').textContent =
    `${data.dates.join(' 至 ')}，北京时间。每日新增 AI 任务限额 ${data.ai_limit}，其中按缺口自动尝试最多 ${data.auto} 次。`
  el('board').hidden = el('exit').hidden = false
  el('access').hidden = true
  render()
}
async function openItem(id) {
  showEditor(await request('items/' + id))
}
function compare() {
  const rev = el('versions').value
  const item = current?.versions.find((x) => String(x.rev) === rev)
  const doc = item?.document || current?.document
  el('restore').hidden = !item || !['standard', 'reviewed', 'premium'].includes(item.state)
  el('original').textContent = doc
    ? [
        doc.name,
        source[doc.source] + ' · ' + state[item?.state || current.state],
        (doc.servings || '未定') + ' 人 · ' + (doc.minutes || '未定') + ' 分钟 · ' + doc.role,
        '主料　' + doc.main.join('、'),
        '别名　' + doc.aliases.join('、'),
        '',
        ...doc.ingredients.map((i) => i.name + '　' + (i.amount || '未注明用量')),
        '',
        ...doc.steps.map((v, i) => i + 1 + '. ' + v),
      ].join('\n')
    : '新建菜谱后先保存草稿，再对照并发布。'
}
function showEditor(item, name = '') {
  current = item
  changed = false
  const draft = item?.versions.find((x) => x.rev === item.draft)
  const d = draft?.document ||
    item?.document || { name, role: '主菜', main: [], aliases: [], ingredients: [], steps: [] }
  el('caption').textContent = item ? '#' + item.id + '　' + item.name : '新菜谱'
  el('alerts').textContent = item
    ? [state[item.state], ...item.errors, ...item.warnings.map((n) => '检查 ' + n)].join(' · ')
    : ''
  el('draft-label').textContent = draft ? source[d.source] + ' · 草稿 v' + draft.rev : '修改草稿'
  for (const k of ['name', 'role', 'servings', 'minutes']) field(k).value = d[k] ?? ''
  for (const k of ['main', 'aliases']) field(k).value = d[k].join('、')
  field('steps').value = d.steps.join('\n')
  field('ingredients').value = d.ingredients.map((v) => [v.name, v.amount].join(' | ')).join('\n')
  el('versions').replaceChildren(
    new Option('当前记录', ''),
    ...(item?.versions || []).map((v) => new Option('v' + v.rev + ' ' + labels[v.action], String(v.rev)))
  )
  el('publish').hidden = !item
  el('disable').hidden = !item || item.state === 'draft'
  el('generate').hidden = !!draft || !data.ai_limit
  el('discard').hidden = !draft
  compare()
  if (!el('editor').open) el('editor').showModal()
  el('editor').scrollTop = 0
}
function doc() {
  function values(name, sep) {
    return field(name)
      .value.split(sep)
      .map((s) => s.trim())
      .filter(Boolean)
  }
  const ingredients = values('ingredients', '\n').map((s) => {
    const [name, amount = '', ...tail] = s.split('|').map((v) => v.trim())
    if (tail.length) throw Error('用料每行只需一个 | 分隔符')
    return { name, amount }
  })
  return {
    name: field('name').value.trim(),
    role: field('role').value,
    servings: +field('servings').value || null,
    minutes: +field('minutes').value || null,
    ingredients,
    steps: values('steps', '\n'),
    main: values('main', /[、,，]/),
    aliases: values('aliases', /[、,，]/),
  }
}
function draftWarning() {
  return current?.draft ? '停用并清除当前草稿？仍可查看历史版本。' : '暂时下架此菜谱？'
}
async function act(action) {
  if (
    changed &&
    action !== 'draft' &&
    !(action === 'generate' && !current && !field('steps').value && !field('ingredients').value)
  )
    throw Error('请先保存改动，或关闭后重开')
  if (
    action !== 'draft' &&
    !confirm(
      {
        approve: '确认已逐项核对内容，并发布保存的版本？',
        feature: '确认本人已试做，并发布为精品？',
        generate: '使用模型生成草稿并独立复核？会占用今日额度。',
        disable: draftWarning(),
        restore: '将这个历史发布版恢复为当前版本？',
        discard: '放弃当前草稿？',
      }[action]
    )
  )
    return
  const payload = action === 'draft' ? doc() : undefined
  const result = current
    ? await request('items/' + current.id, {
        action,
        rev: current.rev,
        document: payload,
        target: action === 'restore' ? Number(el('versions').value) : undefined,
      })
    : action === 'generate'
      ? await request('generate', { name: field('name').value.trim() })
      : await request('items', payload)
  if (result.deleted) {
    el('editor').close()
    await refresh()
    tell('已放弃新菜谱草稿')
    return
  }
  showEditor(result)
  await refresh()
  tell(action === 'draft' ? '草稿已保存，原版未改动' : '已完成 · v' + result.rev)
}
el('access').onsubmit = work(async () => {
  el('notice').hidden = true
  key = el('token').value.trim()
  el('token').value = ''
  openTab('browse')
  await refresh()
})
el('exit').onclick = logout
el('reload').onclick = el('days').onchange = work(refresh)
el('filter').onchange = el('search').oninput = () => {
  page = 0
  render()
}
el('prev').onclick = () => {
  page--
  render()
}
el('next').onclick = () => {
  page++
  render()
}
for (const name of ['browse', 'needs', 'reports']) el(name).onclick = () => openTab(name)
el('versions').onchange = compare
el('create').onclick = () => showEditor(null)
el('close').onclick = () => {
  if (!changed || confirm('放弃未保存的改动？')) el('editor').close()
}
el('editor').oncancel = (e) => {
  if (changed && !confirm('放弃未保存的改动？')) e.preventDefault()
}
el('doc').oninput = () => {
  changed = true
}
el('doc').onsubmit = work(() => act('draft'))
for (const action of ['approve', 'disable', 'restore', 'feature', 'discard', 'generate'])
  el(action).onclick = work(() => act(action))
window.addEventListener('pagehide', logout)
