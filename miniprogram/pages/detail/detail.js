const api = require('../../utils/api.js')

const TYPE_TEXT = {
  fall: '跌倒',
  sit: '久坐未动',
  still: '长时间静止',
  leave: '离开画面',
  night: '夜间活动'
}

// 接收人层级（对应 contacts.json 的 tier 字段）
const TIER_TEXT = {
  resident: '本人',
  livein: '同住保姆',
  child: '子女',
  village: '村委值班'
}

// 投递通道。webhook 是本地演练用的假通道，界面上标清楚，别让人以为真发了短信。
const CHANNEL_TEXT = {
  weixin: '微信',
  webhook: '本地回调',
  console: '本机日志',
  sms: '短信',
  email: '邮件'
}

// 帧回放的最小间隔。端侧钉帧是按真实 5 fps 抓的（相邻约 0.3 秒），
// 但网络取图不可能跟上真实节奏，太密的 timeout 会让"播放"变成抽帧幻灯片。
// 200 ms 是实测能看清"人怎么下去的"又不至于拖沓的下限。
const MIN_FRAME_MS = 200
const MAX_FRAME_MS = 700
const DEF_FRAME_MS = 320

Page({
  data: {
    id: null,
    loading: true,
    errMsg: '',
    alert: null,
    event: null,
    verdict: null,
    deliveries: [],
    imgUrl: '',
    imgOk: true,
    typeText: '—',
    lvKey: 'L0',
    lvText: '记录',
    lvColor: '#9ca3af',
    timeFull: '',
    busy: false,

    // ---- 帧回放 ----
    frames: [],        // [{i, url, ts, label, key}]
    framesN: 0,
    cur: 0,
    curLabel: '',
    playing: false,
    played: false,     // 是否已经自动播过一轮（避免每次 setData 都重播）
    spanText: '',      // 例如「前后 1.9 秒」
    hasFrames: false
  },

  onLoad(q) {
    const id = Number(q && q.id)
    if (!id) {
      this.setData({ loading: false, errMsg: '缺少告警编号' })
      return
    }
    this.setData({ id })
    this.load(id)
  },

  load(id) {
    this.setData({ loading: true, errMsg: '' })

    // 单条接口（2026-11-15 补进后端）。以前是从 /api/alerts?limit=100 里 find，
    // 告警超过 100 条就会"点进去说不存在"，那种 bug 演示时最难解释。
    api.get('/api/alerts/' + id)
      .then((a) => {
        if (!a || !a.id) throw new Error('这条告警不存在（可能是数据库被重置了）')

        const lv = api.levelMeta(a.level)
        const base = {
          alert: a,
          lvKey: lv.key,
          lvText: lv.text,
          lvColor: lv.color,
          timeFull: api.fmtTime(a.created_at)
        }
        this.setData(base)

        // 有 event_id 才去拉事件详情和图；没有就只显示告警本身
        const tasks = [api.get('/api/alerts/' + id + '/deliveries').catch(() => ({ items: [] }))]
        if (a.event_id) {
          tasks.push(api.get('/api/events/' + a.event_id).catch(() => null))
        } else {
          tasks.push(Promise.resolve(null))
        }

        return Promise.all(tasks).then(([dl, ev]) => {
          const deliveries = ((dl && dl.items) || []).map((d) => ({
            id: d.id,
            tierText: TIER_TEXT[d.tier] || d.tier || '—',
            target: d.target || '—',
            channel: CHANNEL_TEXT[d.channel] || d.channel || '—',
            ok: d.status === 'ok' || d.status === 'sent' || d.status === 'acked',
            statusText: ({
              ok: '已送达',
              sent: '已发送',
              // submitted = 网关收下了，但我们无法证明对方真的收到（微信 ClawBot 就是这种）。
              // 界面必须说清，别打绿标骗自己（BUG-064）。
              submitted: '已交网关',
              acked: '已确认',
              queued: '排队中',
              pending: '排队中',
              failed: '失败',
              popped: '已升级',
              skipped: '跳过'
            })[d.status] || (d.status || '未知'),
            hint: d.status === 'submitted' ? '网关已受理，但拿不到送达回执' : '',
            at: api.fmtTime(d.sent_at || d.created_at),
            err: d.error || ''
          }))

          let imgUrl = ''
          if (ev && ev.thumb_url) {
            imgUrl = api.thumbUrl(a.event_id) + '?t=' + Date.now()
          } else if (!ev) {
            // 没事件图就退到实时画面，至少让人看到"现在长什么样"
            imgUrl = api.liveUrl() + '?t=' + Date.now()
          }

          const fx = this._buildFrames(ev, a.event_id)

          this.setData(Object.assign({
            event: ev,
            verdict: ev && ev.verdict ? ev.verdict : null,
            deliveries,
            imgUrl,
            typeText: (ev && TYPE_TEXT[ev.type]) || (ev && ev.type) || '—',
            loading: false
          }, fx, {
            curLabel: fx.frames.length ? fx.frames[0].label : ''
          }))

          // 自动播一轮：家属点进告警，最想知道的不是"哪年哪月哪一秒"，
          // 是"我妈到底怎么倒的"。先给他看，再让他看文字。
          // 延迟 400ms 是给 image 组件一点时间把前几帧解码出来，否则第一下会闪白。
          if (fx.hasFrames && !this.data.played) {
            this.setData({ played: true })
            this._autoTimer = setTimeout(() => this.play(), 400)
          }
        })
      })
      .catch((e) => {
        this.setData({ loading: false, errMsg: e.message || '加载失败' })
      })
  },

  onImgError() {
    this.setData({ imgOk: false })
  },

  // ------------------------------------------------------------------
  // 帧回放
  // ------------------------------------------------------------------
  // 钉帧是端侧环形缓冲里抽出来的连拍（事件时刻前后各约 2 秒，5 fps）。
  // 它不是视频，也没有声音——这一点必须写在界面上，不能让家属以为
  // 自己看到的是"监控录像"，出事时那是要担责任的说法。
  _buildFrames(ev, eventId) {
    const urls = (ev && ev.frame_urls) || []
    if (!urls.length) {
      return { frames: [], framesN: 0, hasFrames: false, spanText: '' }
    }

    // frames_ts 从 SQLite 里读出来可能是 JSON 字符串（老事件还有 null）。
    // 长度对不上一律按等间隔处理，宁可时间标签不准，也不能下标越界崩页面。
    let ts = ev.frames_ts
    if (typeof ts === 'string') {
      try {
        ts = JSON.parse(ts)
      } catch (e) {
        ts = null
      }
    }
    if (!Array.isArray(ts) || ts.length !== urls.length) ts = null

    // thumb_path 形如 ev544_006.jpg，末三位就是这一帧在序列里的序号。
    // 认出它，前端就能在时间条上把"家属第一眼看到的那张"标出来。
    let keyIdx = -1
    if (ev.thumb_path) {
      const m = /_(\d+)\.jpg$/i.exec(ev.thumb_path)
      if (m) keyIdx = Number(m[1])
    }

    const bust = Date.now()
    const mid = Math.floor(urls.length / 2)
    const frames = urls.map((u, i) => {
      const t = ts ? Number(ts[i]) : (i - mid) * 0.3
      return {
        i,
        url: api.frameUrl(eventId, i, bust),
        ts: t,
        label: (t > 0 ? '+' : '') + t.toFixed(1) + 's',
        key: i === keyIdx
      }
    })

    const span = ts
      ? Math.max(Math.abs(Number(ts[0])), Math.abs(Number(ts[ts.length - 1])))
      : 2.0

    return {
      frames,
      framesN: frames.length,
      hasFrames: true,
      spanText: span.toFixed(1)
    }
  },

  // 播一遍。播到末尾就停，不循环——循环会让人以为这事还在发生。
  play() {
    const n = this.data.framesN
    if (n < 2) return
    this.stopPlay()
    const from = this.data.cur >= n - 1 ? 0 : this.data.cur
    this.setData({
      cur: from,
      curLabel: this.data.frames[from].label,
      playing: true
    })
    this._step(from)
  },

  _step(i) {
    const frames = this.data.frames
    if (!frames || i >= frames.length - 1) {
      this.setData({ playing: false })
      return
    }
    // 按两帧的真实时间差走，这样"倒下去用了多久"在观感上是对的。
    // 但真实间隔常有 0.28~0.35 秒的抖动，直接照搬会一顿一顿，所以夹在
    // [200, 700] ms 之间——既不快到看不清，也不慢到像卡住。
    const dt = Math.abs((frames[i + 1].ts - frames[i].ts) * 1000)
    const wait = Math.min(MAX_FRAME_MS, Math.max(MIN_FRAME_MS, dt || DEF_FRAME_MS))
    this._timer = setTimeout(() => {
      const nx = i + 1
      this.setData({ cur: nx, curLabel: frames[nx].label })
      this._step(nx)
    }, wait)
  },

  stopPlay() {
    if (this._timer) {
      clearTimeout(this._timer)
      this._timer = null
    }
    if (this._autoTimer) {
      clearTimeout(this._autoTimer)
      this._autoTimer = null
    }
  },

  togglePlay() {
    if (this.data.playing) {
      this.stopPlay()
      this.setData({ playing: false })
    } else {
      this.play()
    }
  },

  // 点时间条跳到某一帧（停在那一帧，不自动继续播）
  seek(e) {
    const i = Number(e.currentTarget.dataset.i)
    const frames = this.data.frames
    if (!frames || !frames[i]) return
    this.stopPlay()
    this.setData({ cur: i, curLabel: frames[i].label, playing: false })
  },

  // 点大图全屏。把整组帧一起传进去，家属可以左右滑着看前后对比——
  // 这正是小程序原生预览比自绘播放器强的地方，不用自己写手势。
  previewFrame() {
    const frames = this.data.frames
    if (!frames || !frames.length) {
      if (this.data.imgUrl) wx.previewImage({ urls: [this.data.imgUrl] })
      return
    }
    const urls = frames.map((f) => f.url)
    wx.previewImage({ urls, current: urls[this.data.cur] || urls[0] })
  },

  onUnload() {
    this.stopPlay()
  },

  // 「我已查看」—— 这一下不只是改个状态，后端会连带把投递标成 acked，
  // 否则升级巡视会继续往上叫人。
  onAck() {
    if (this.data.busy || !this.data.alert) return
    this.setData({ busy: true })
    api.post('/api/alerts/' + this.data.id + '/ack')
      .then(() => {
        wx.showToast({ title: '已确认查收', icon: 'success' })
        this.setData({ busy: false })
        this.load(this.data.id)
      })
      .catch((e) => {
        this.setData({ busy: false })
        wx.showModal({ title: '确认失败', content: e.message, showCancel: false })
      })
  },

  // 标记误报：比加十个阈值都有用的那个按钮
  onFalseAlarm() {
    if (this.data.busy || !this.data.alert) return
    wx.showModal({
      title: '标记为误报',
      content: '标记后这类告警会安静一段时间，不再反复打扰。确定吗？',
      confirmText: '确认误报',
      confirmColor: '#dc2626',
      success: (r) => {
        if (!r.confirm) return
        this.setData({ busy: true })
        api.post('/api/alerts/' + this.data.id + '/false-alarm')
          .then((res) => {
            const s = res && res.suppress_s
            wx.showToast({
              title: s ? ('已静默 ' + Math.round(s / 60) + ' 分钟') : '已记下',
              icon: 'success'
            })
            this.setData({ busy: false })
            this.load(this.data.id)
          })
          .catch((e) => {
            this.setData({ busy: false })
            wx.showModal({ title: '操作失败', content: e.message, showCancel: false })
          })
      }
    })
  },

  onRetry() {
    this.load(this.data.id)
  },

  previewImg() {
    if (!this.data.imgUrl) return
    wx.previewImage({ urls: [this.data.imgUrl] })
  }
})
