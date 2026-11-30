const api = require('../../utils/api.js')

const TYPE_TEXT = {
  fall: '跌倒',
  sit: '久坐未动',
  still: '长时间静止',
  leave: '离开画面',
  night: '夜间活动'
}

Page({
  data: {
    loading: true,
    generating: false,
    errMsg: '',
    report: null,
    m: null,          // 拍平后的指标，模板里好写
    verifyText: '',
    verifyCls: '',
    summary: '',
    dayText: ''
  },

  onLoad() {
    this.load()
  },

  onShow() {
    // 从告警页切回来时顺便刷新，避免看到昨天的
    if (!this.data.loading && !this.data.report) this.load()
  },

  onPullDownRefresh() {
    this.load()
    wx.stopPullDownRefresh()
  },

  load() {
    this.setData({ loading: true, errMsg: '' })
    api.get('/api/reports/latest', { period: 'day' })
      .then((r) => this.apply(r))
      .catch((e) => {
        // 404 = 还没生成过，这不算错误，给个生成入口就行
        if (/404|还没有|没有/.test(e.message || '')) {
          this.setData({ loading: false, report: null, errMsg: '' })
        } else {
          this.setData({ loading: false, errMsg: e.message || '加载失败' })
        }
      })
  },

  apply(r) {
    const mt = r.metrics || {}
    const ev = mt.events || {}
    const al = mt.alerts || {}
    const rs = mt.response || {}
    const dv = mt.delivery || {}
    const rv = mt.review || {}

    const verify = r.verify || ''
    const vmap = {
      ok: { text: '数字已逐项核对', cls: 'ok' },
      mismatch: { text: '数字未通过核对', cls: 'wait' },
      template: { text: '模板生成（未用模型）', cls: '' }
    }
    const v = vmap[verify] || { text: verify || '未标记', cls: '' }

    // 主要事件类型：取 by_type 里条数最多的那个
    let mainType = '—'
    let mainCount = 0
    Object.keys(ev.by_type || {}).forEach((k) => {
      const c = Number(ev.by_type[k]) || 0
      if (c > mainCount) {
        mainCount = c
        mainType = TYPE_TEXT[k] || k
      }
    })

    this.setData({
      loading: false,
      errMsg: '',
      report: r,
      dayText: r.label || '—',
      summary: r.summary || '',
      verifyText: v.text,
      verifyCls: v.cls,
      m: {
        evTotal: ev.total || 0,
        alTotal: al.total || 0,
        falseAlarms: al.false_alarms || 0,
        ackRate: al.total ? Math.round(((rs.ack_rate || 0) * 100)) : 0,
        avgAck: rs.avg_ack_s || 0,
        delivered: dv.total || 0,
        failed: dv.failed || 0,
        reviewed: rv.count || 0,
        byType: ev.by_type || {},
        mainType: mainCount > 0 ? (mainType + ' ' + mainCount + ' 次') : '—',
        busiest: ev.busiest_hour_events || 0,
        topRule: mt.top_rule || null
      }
    })
  },

  onGenerate() {
    if (this.data.generating) return
    this.setData({ generating: true })
    wx.showLoading({ title: '生成中', mask: true })
    // use_llm=true 会调模型。实测 6.31 s，比默认 8 s 超时只差一线——
    // 模型稍慢前端就弹"失败"而后端其实成功了，所以这里必须放宽到 60 s。
    api.post('/api/reports/generate?period=day', {}, 60000)
      .then((r) => {
        wx.hideLoading()
        this.setData({ generating: false })
        this.apply(r)
        wx.showToast({ title: '已生成', icon: 'success' })
      })
      .catch((e) => {
        wx.hideLoading()
        this.setData({ generating: false })
        wx.showModal({ title: '生成失败', content: e.message, showCancel: false })
      })
  },

  onRetry() {
    this.load()
  }
})
