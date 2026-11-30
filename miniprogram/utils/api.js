// 后端接口封装。所有请求打到演示电脑的 FastAPI :8787。
// 真机预览前记得在开发者工具里勾「不校验合法域名」。

function base() {
  return getApp().globalData.baseUrl
}

function request(path, options) {
  const opts = options || {}
  return new Promise((resolve, reject) => {
    wx.request({
      url: base() + path,
      method: opts.method || 'GET',
      data: opts.data || {},
      timeout: opts.timeout || 8000,
      header: { 'content-type': 'application/json' },
      success(res) {
        if (res.statusCode >= 200 && res.statusCode < 300) {
          resolve(res.data)
        } else {
          // 后端的错误体是 {"detail": "..."}，直接抽出来给人看
          const d = res.data && res.data.detail
          reject(new Error(typeof d === 'string' ? d : ('HTTP ' + res.statusCode)))
        }
      },
      fail(err) {
        // 真机上这里最常见，通常是三种：不同 WiFi / 电脑防火墙 / 后端没起
        reject(new Error(err.errMsg || '网络请求失败'))
      }
    })
  })
}

// 级别数字 → 展示用
function levelMeta(level) {
  const n = Number(level)
  if (n >= 3) return { key: 'L3', text: '紧急', color: '#dc2626' }
  if (n === 2) return { key: 'L2', text: '重要', color: '#ea580c' }
  if (n === 1) return { key: 'L1', text: '关注', color: '#ca8a04' }
  return { key: 'L0', text: '记录', color: '#9ca3af' }
}

// 毫秒时间戳 → “今天 14:32” / “11-14 14:32”
function fmtTime(ms) {
  if (!ms) return '—'
  const d = new Date(Number(ms))
  const p = (v) => (v < 10 ? '0' + v : '' + v)
  const now = new Date()
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  const hm = p(d.getHours()) + ':' + p(d.getMinutes())
  if (sameDay) return '今天 ' + hm
  return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + hm
}

// 相对时间，列表上用这个更直观
function ago(ms) {
  if (!ms) return '—'
  const diff = Date.now() - Number(ms)
  if (diff < 0) return fmtTime(ms)
  const m = Math.floor(diff / 60000)
  if (m < 1) return '刚刚'
  if (m < 60) return m + ' 分钟前'
  const h = Math.floor(m / 60)
  if (h < 24) return h + ' 小时前'
  const dd = Math.floor(h / 24)
  if (dd < 7) return dd + ' 天前'
  return fmtTime(ms)
}

module.exports = {
  request,
  levelMeta,
  fmtTime,
  ago,
  // timeout 可选：triage 会真跑模型/规则，比普通读接口慢，得单独放宽
  get: (p, d, timeout) => request(p, { data: d, timeout }),
  post: (p, d, timeout) => request(p, { method: 'POST', data: d, timeout }),
  thumbUrl: (eventId) => base() + '/api/events/' + eventId + '/thumb',
  liveUrl: () => base() + '/api/camera/latest.jpg',
  // 事件钉帧：idx 是这一帧在该事件帧序列里的序号（0 起）。
  // 加时间戳参数是为了绕开小程序图片缓存——同一事件重播时不会拿到旧图。
  frameUrl: (eventId, idx, bust) =>
    base() + '/api/events/' + eventId + '/frame/' + idx + (bust ? '?t=' + bust : '')
}
