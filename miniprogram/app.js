// FallCare 家属端小程序
//
// 演示环境说明（重要，别在汇报里说错）：
//   1. 后端跑在演示电脑上（FastAPI :8787），手机和电脑必须连同一个 WiFi。
//   2. 请求地址是局域网 IP，不是 https 域名。真机预览前必须在开发者工具
//      「详情 → 本地设置」里勾上「不校验合法域名、web-view（业务域名）、TLS 版本以及 HTTPS 证书」。
//      线上正式版走不通，那是另一个话题（要备案域名 + https）。
//   3. 这个界面扮演的是「长子王建国」的家属端，不是老人本人。

// 演示地址：电脑的局域网 IP。换了 WiFi 就改这一行。
const LAN_BASE = 'http://192.168.86.2:8787'

// 上线后填这里（需备案域名 + https，见说明书 8.2）。现在留占位，
// 故意不用它能跑——真到上线那天才会被走到。
const CLOUD_BASE = 'https://api.example.com'

// 按运行环境自动选。开发版/体验版都走局域网，正式版才走域名。
// 这样同一份代码：开发者工具不用改、真机预览不用改、将来上传也不用改。
const ENV_BASE = {
  develop: LAN_BASE,
  trial: LAN_BASE,
  release: CLOUD_BASE
}

App({
  globalData: {
    baseUrl: LAN_BASE,
    env: 'develop',
    // 家属身份：目前后端没有登录态，这个字段只用于界面显示，
    // 真实回执（ack）走的是后端 alerts 表，不依赖它。
    viewer: {
      name: '王建国',
      relation: '长子',
      elderName: '王秀兰',
      elderAge: 78,
      elderLive: '独居'
    }
  },

  onLaunch() {
    let env = 'develop'
    try {
      // develop | trial | release
      env = wx.getAccountInfoSync().miniProgram.envVersion || 'develop'
    } catch (e) {
      // 极老的调试基础库拿不到，按开发版处理就行
    }

    // 应急通道：演示现场换了 WiFi、IP 变了，不用改代码重编译，
    // 在开发者工具 Console 里执行
    //   wx.setStorageSync('baseUrl', 'http://新IP:8787')
    // 再点「编译」即可。清掉用 wx.removeStorageSync('baseUrl')。
    let override = ''
    try {
      override = wx.getStorageSync('baseUrl') || ''
    } catch (e) {}

    const url = override || ENV_BASE[env] || LAN_BASE

    this.globalData.env = env
    this.globalData.baseUrl = url
    console.log('[FallCare] env =', env, '| baseUrl =', url, override ? '(来自本地覆盖)' : '')
  }
})
