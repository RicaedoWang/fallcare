const api = require('../../utils/api.js')

// 实时画面两张之间的间隔（毫秒）。
//
// 之前画面刷新是挂在 refresh() 里的，而 refresh 每 20 秒才跑一次 ——
// 也就是说板子推 5~8 fps，小程序每 20 秒才去取一张，实际 0.05 fps，
// 比放 PPT 还慢 20 倍。这是本文件最大的一个错，改在这里。
//
// 200 ms ≈ 5 fps，跟板端 UART 上限对齐；前端再快也没用，后端只有一张最新帧。
const LIVE_INTERVAL = 200

// 姿态状态的轮询间隔（毫秒）。
//
// 画面走 /api/camera/latest.jpg，但"现在摔没摔"这个结论不在图里——它是端侧
// HBT 心跳里的一个字段（st）。所以必须另开一路去拉 /api/camera/status。
// 端侧状态跃迁时会立刻补发一条心跳，700ms 足够让标签在一秒内亮起来；
// 再快只是把后端当压力测试机。
const POSTURE_INTERVAL = 700

Page({
  data: {
    viewer: {},
    camOnline: false,
    camText: '检测中',
    loading: true,
    errMsg: '',
    alerts: [],
    // 统计：从最近 100 条告警里算，家人只关心「有多少我还没处理」
    stat: { total: 0, pending: 0, handled: 0 },
    liveUrl: '',
    liveKey: 0,
    liveOk: false,
    liveFps: '—',
    // 实时画面默认是关的。端侧 5 fps 推流的代价是单帧 150~160 ms 的 UART 占用，
    // 没人看的时候推它纯属烧电——家属点「看实时」才让板子开始推（后端发 LIVE1）。
    liveOn: false,
    liveWaking: false,
    lastSync: '',
    // 画面上的状态标签：正常 / 疑似摔倒 / 摔倒
    posture: { code: 'unknown', text: '等待判定', sub: '' }
  },

  onLoad() {
    const g = getApp().globalData
    this.setData({ viewer: g.viewer, liveUrl: api.liveUrl() })
    this.refresh()
  },

  onShow() {
    // 从详情页返回时要更新状态（可能刚点了「我已查看」）
    if (!this.data.loading) this.refresh()
    this.startTimer()
    // 只有家属真的点开过实时画面，回来时才继续刷。默认不推流。
    if (this.data.liveOn) this.startLive()
    this.startPosture()
  },

  onHide() {
    this.stopTimer()
    this.stopLive()
    this.stopPosture()
  },

  onUnload() {
    this.stopTimer()
    this.stopLive()
    this.stopPosture()
  },

  startTimer() {
    this.stopTimer()
    // 20 秒一轮。够快能看到新告警，又不至于把后端打爆。
    // 注意：这个只管「告警列表」，不管画面，画面另有自己的循环（见 startLive）。
    this._timer = setInterval(() => this.refresh(true), 20000)
  },

  stopTimer() {
    if (this._timer) {
      clearInterval(this._timer)
      this._timer = null
    }
  },

  // ---- 按需唤醒实时画面 ----
  //
  // 端侧的推流默认是关的（后端下发 LIVE0）。家属点这一下，后端会下发 LIVE1
  // 并**等第一帧到手才返回**，所以拿 200 就可以直接把 image 挂上去，不用前端自己写重试。
  // 板子从收到指令到吐出第一帧约 0.3~1 秒，等的过程界面显示"正在唤醒"。
  openLive() {
    if (this.data.liveWaking || this.data.liveOn) return
    this.setData({ liveWaking: true })
    api.get('/api/camera/live', { on: 1, wait: 4 }, 15000)
      .then((r) => {
        this.setData({
          liveOn: true,
          liveWaking: false,
          liveUrl: api.liveUrl(),
          liveOk: false
        })
        this.startLive()
        this.startPosture()
        if (!r || !r.ok) {
          // 指令下去了但 4 秒内没帧：不当作失败，循环会一张张重试，
          // 真拿不到会由 onLiveError 把文字改成"画面取不到"。
          console.warn('[live] 唤醒超时，交给重试循环', r)
        }
      })
      .catch((e) => {
        this.setData({ liveWaking: false })
        wx.showToast({ title: '唤醒失败：' + (e.message || ''), icon: 'none' })
      })
  },

  closeLive() {
    this.stopLive()
    this.setData({ liveOn: false, liveOk: false, liveFps: '—' })
    // 关页面就通知板子停推。注意这只是"礼貌通知"——真正兜底的是后端那个
    // 8 秒无人看就自动关流的守护线程（前端被杀进程时这条请求根本发不出去）。
    api.get('/api/camera/live', { on: 0 }).catch(() => {})
  },

  // ---- 实时画面：串行驱动，不是死定时器 ----
  //
  // 为什么不用 setInterval 直接改 src：网络一慢，请求就堆积，界面越刷越滞后，
  // 最后呈现的是十几秒前的画面还以为是"卡"。改成「这一张加载完了，再取下一张」，
  // 自动跟着实际带宽走，慢的时候掉帧而不是积压。
  startLive() {
    this.stopLive()
    this._liveCount = 0
    this._liveT0 = Date.now()
    this.tickLive(0)
  },

  stopLive() {
    if (this._liveTimer) {
      clearTimeout(this._liveTimer)
      this._liveTimer = null
    }
    // 离开页面就别再算了，否则回来时 fps 数值是拿离开期间的时间算的
    this._liveCount = 0
    this._liveT0 = 0
  },

  tickLive(delay) {
    if (this._liveTimer) clearTimeout(this._liveTimer)
    const wait = typeof delay === 'number' ? delay : LIVE_INTERVAL
    this._liveTimer = setTimeout(() => {
      if (!this.data.camOnline) return
      this.setData({ liveKey: Date.now() })
    }, wait)
  },

  // ---- 姿态状态：和画面分开的一路轮询 ----
  //
  // 画面是"证据"，状态是"结论"。结论来自端侧 HBT 心跳（st 字段），
  // 后端原样透出，这里只负责显示，绝不在前端二次推断。
  startPosture() {
    this.stopPosture()
    this._postureTimer = setInterval(() => this.pollPosture(), POSTURE_INTERVAL)
  },

  stopPosture() {
    if (this._postureTimer) {
      clearInterval(this._postureTimer)
      this._postureTimer = null
    }
  },

  pollPosture() {
    if (!this.data.camOnline) return
    api.get('/api/camera/status')
      .then((cam) => {
        if (cam) this.applyPosture(cam.posture, !!cam.live)
      })
      .catch(() => {
        // 拉不到就保持上一帧的显示，别把"网络抖了"写成"正常"
      })
  },

  applyPosture(p, live) {
    let code = 'unknown'
    let text = '等待判定'
    let sub = ''

    if (!live) {
      text = '画面中断'
    } else if (p && p.st >= 0) {
      code = p.code || 'unknown'
      text = p.text || '未知'
      const bits = []
      if (p.score !== undefined && p.score !== null) bits.push('p=' + Number(p.score).toFixed(2))
      if (p.ev !== undefined && p.ev !== null) bits.push('证据' + p.ev)
      if (p.age_s !== undefined && p.age_s !== null) bits.push(p.age_s + 's 前')
      sub = bits.join(' · ')
    }

    // 内容没变就别 setData —— 700ms 一次的无意义重渲染照样会卡
    const cur = this.data.posture
    if (cur.code === code && cur.text === text && cur.sub === sub) return
    this.setData({ posture: { code: code, text: text, sub: sub } })
  },

  onLiveLoad() {    // 这一张到了。先更新状态，再排下一张。
    if (!this.data.liveOk) this.setData({ liveOk: true })

    // 实测刷新率：每 3 秒结算一次，别每帧都 setData 去算
    const now = Date.now()
    if (!this._liveT0) this._liveT0 = now
    this._liveCount = (this._liveCount || 0) + 1
    const span = (now - this._liveT0) / 1000
    if (span >= 3) {
      const fps = this._liveCount / span
      this.setData({ liveFps: fps.toFixed(1) })
      this._liveCount = 0
      this._liveT0 = now
    }

    this.tickLive()
  },

  onPullDownRefresh() {
    this.refresh().then(() => wx.stopPullDownRefresh())
  },

  refresh(silent) {
    if (!silent) this.setData({ loading: true, errMsg: '' })

    const pAlerts = api.get('/api/alerts', { limit: 100 })
    const pCam = api.get('/api/camera/status').catch(() => null)

    return Promise.all([pAlerts, pCam])
      .then(([rows, cam]) => {
        const list = (rows || [])
          // 前端兜底：L0 是「只记录、无需告警」的占位，不该出现在家属眼前。
          // 后端 recent_alerts 已经过滤过 level<=0，这里再挡一道防脏数据漏进来。
          .filter((r) => Number(r.level) > 0)
          .map((r) => {
          const lv = api.levelMeta(r.level)
          const handled = !!r.ack_at || !!r.false_alarm
          return {
            id: r.id,
            event_id: r.event_id,
            reason: r.reason || r.rule_why || '(无描述)',
            rule_id: r.rule_id || '',
            lvKey: lv.key,
            lvText: lv.text,
            lvColor: lv.color,
            timeText: api.ago(r.created_at),
            fullTime: api.fmtTime(r.created_at),
            handled: handled,
            isFalse: !!r.false_alarm,
            stateText: r.false_alarm ? '已标误报' : (r.ack_at ? '已查看' : '待处理'),
            stateCls: r.false_alarm ? 'fa' : (r.ack_at ? 'ok' : 'wait')
          }
        })

        let pending = 0
        let handled = 0
        list.forEach((a) => (a.handled ? handled++ : pending++))

        // 后端字段是 enabled（摄像头模块有没有启用）+ live（帧龄是否在阈值内）。
        // 但按需推流之后，没人看画面时 "live" 天然就是 false——拿它判"设备在线"
        // 会把一块好好跑着的板子说成"断流"。所以补一条 HBT 心跳帧龄：
        // 心跳走的是控制通道，不受推流开关影响，端侧每 30 帧发一条（约 6~9 秒）。
        const opened = !!(cam && cam.enabled)
        const hbtAge = cam && cam.posture ? cam.posture.age_s : null
        const hbtFresh = hbtAge !== null && hbtAge !== undefined && hbtAge < 20
        const online = opened && (!!cam.live || hbtFresh)

        let camText
        if (!opened) camText = '摄像机未接入'
        else if (!online) camText = '摄像机断流'
        else if (cam.live) camText = '摄像机在线 · ' + Number(cam.fps || 0).toFixed(1) + ' fps'
        else camText = '摄像机在线 · 实时画面未开启'

        this.setData({
          alerts: list,
          stat: { total: list.length, pending, handled },
          camOnline: online,
          camText: camText,
          loading: false,
          errMsg: '',
          lastSync: api.fmtTime(Date.now())
        })

        // 摄像头在线状态变了才动画面循环：刚上线就开始刷，掉线就停。
        // 千万别在这里 setData liveKey —— 这个函数 20 秒才跑一次。
        if (online !== this._onlinePrev) {
          this._onlinePrev = online
          if (online) {
            this.startPosture()
            // 家属没点开实时画面就别刷——刷一次就是一次联网取图，
            // 也会把端侧的推流重新点亮（后端见到请求就把 LIVE1 发下去）。
            if (this.data.liveOn) this.startLive()
          } else {
            this.stopLive()
            this.stopPosture()
            this.setData({ liveOk: false, liveFps: '—' })
          }
        }

        // 顺手刷新一次状态标签，跟 20 秒这轮对齐；中间的空档由 pollPosture 补
        this.applyPosture(cam && cam.posture, online)
      })
      .catch((e) => {
        this.setData({
          loading: false,
          camOnline: false,
          camText: '连不上后端',
          errMsg: e.message || '请求失败'
        })
        this.stopLive()
      })
  },

  onLiveError() {
    this.setData({ liveOk: false })
    // 出错也要排下一张，否则一张坏图就把循环永久掐死。
    // 但放慢到 1 秒，别对着故障猛打。
    this.tickLive(1000)
  },

  onRetry() {
    this.refresh()
  },

  goDetail(e) {
    const id = e.currentTarget.dataset.id
    wx.navigateTo({ url: '/pages/detail/detail?id=' + id })
  },

  // 演示用：不用等板子也能造一条完整告警。
  //
  // 必须两步，少一步就白等：
  //   1) POST /api/events/inject  —— 只把事件写库，不产生告警
  //   2) GET  /api/agent/triage/{event_id} —— 跑规则定级，才会写 alerts 表并投递
  // 第一次我只调了第 1 步，结果界面上什么都不出来，就是因为漏了第 2 步。
  injectTest() {
    if (this._injecting) return
    this._injecting = true
    wx.showLoading({ title: '注入中', mask: true })

    api.post('/api/events/inject?type=fall&stage=confirmed&score=0.93&with_thumb=true')
      .then((r) => {
        const eid = r && r.event_id
        if (!eid) throw new Error('注入没有返回 event_id')
        return api.get('/api/agent/triage/' + eid, {}, 60000)
      })
      .then((t) => {
        wx.hideLoading()
        this._injecting = false
        const lv = t && t.level
        wx.showToast({
          title: lv ? ('已生成 L' + lv + ' 告警') : '已生成告警',
          icon: 'success'
        })
        setTimeout(() => this.refresh(), 1500)
      })
      .catch((e) => {
        wx.hideLoading()
        this._injecting = false
        wx.showModal({ title: '注入失败', content: e.message, showCancel: false })
      })
  }
})
