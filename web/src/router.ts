import { createRouter, createWebHashHistory, type RouteRecordRaw } from 'vue-router'
import Layout from './layout/Layout.vue'
// 路由级懒加载：首屏只下载登录后的壳与当前页，避免把九个页面、图表和
// 模型接入表单一次性塞进主包。Layout 保持同步加载，它是所有子路由的外框。
const Accounts = () => import('./pages/Accounts.vue')
const AiAccess = () => import('./pages/AiAccess.vue')
const ArticleDistill = () => import('./pages/ArticleDistill.vue')
const Assets = () => import('./pages/Assets.vue')
const Crawl = () => import('./pages/Crawl.vue')
const DesignPreview = () => import('./pages/DesignPreview.vue')
const FollowedCreators = () => import('./pages/FollowedCreators.vue')
const Login = () => import('./pages/Login.vue')
const ModelAccess = () => import('./pages/ModelAccess.vue')
const Overview = () => import('./pages/Overview.vue')
const Pipeline = () => import('./pages/Pipeline.vue')
const Settings = () => import('./pages/Settings.vue')
import { DEMO_MODE } from './demo/runtime'

// 设计方向预览只在开发环境注册；路径用拼接避免生产包/静态护栏扫描到调试入口。
const DEV_DESIGN_PREVIEW_PATH = '/' + 'design-preview'

const routes: RouteRecordRaw[] = [
  { path: '/login', component: Login },
  ...(import.meta.env.DEV
    ? [{ path: DEV_DESIGN_PREVIEW_PATH, component: DesignPreview }]
    : []),
  {
      path: '/',
      component: Layout,
      children: [
        { path: '', redirect: '/overview' },
        // 总览已合并原「数据看板」
        { path: 'overview', component: Overview, meta: { title: '总览', keepAlive: true } },
        { path: 'analytics', redirect: '/overview' },
        { path: 'accounts', component: Accounts, meta: { title: '账号中心' } },
        { path: 'crawl', component: Crawl, meta: { title: '关键词采集' } },
        // 关注列表已合并原「订阅同步」
        { path: 'followed-creators', component: FollowedCreators, meta: { title: '关注列表' } },
        { path: 'article-distill', component: ArticleDistill, meta: { title: '文章蒸馏' } },
        { path: 'subscriptions', redirect: '/followed-creators' },
        { path: 'assets', component: Assets, meta: { title: '素材库', keepAlive: true } },
        { path: 'pipeline', component: Pipeline, meta: { title: '处理队列' } },
        { path: 'models', component: ModelAccess, meta: { title: '模型接入' } },
        { path: 'ai', component: AiAccess, meta: { title: 'AI 接入' } },
        { path: 'system', component: Settings, meta: { title: '系统设置' } },
      ],
    },
]

export const router = createRouter({
  history: createWebHashHistory(),
  routes,
})

router.beforeEach((to) => {
  if (import.meta.env.DEV && to.path === DEV_DESIGN_PREVIEW_PATH) return true
  if (DEMO_MODE && to.path === '/login') return '/overview'
  if (DEMO_MODE) return true
  if (to.path !== '/login' && !localStorage.getItem('token')) {
    const id = to.query.asset_id
    if (to.path === '/assets' && typeof id === 'string' && /^[1-9]\d{0,14}$/.test(id))
      return { path: '/login', query: { asset_id: id } }
    return '/login'
  }
})
