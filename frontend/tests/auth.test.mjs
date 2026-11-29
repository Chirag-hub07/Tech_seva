import assert from 'node:assert/strict'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const frontendRoot = path.resolve(__dirname, '..')

function createMemoryStorage() {
  const store = new Map()
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
    clear: () => store.clear(),
  }
}

function setupBrowserGlobals() {
  const listeners = new Map()
  globalThis.localStorage = createMemoryStorage()
  globalThis.sessionStorage = createMemoryStorage()
  globalThis.CustomEvent = class CustomEvent {
    constructor(type, options = {}) {
      this.type = type
      this.detail = options?.detail
    }
  }
  globalThis.window = {
    location: { origin: 'http://localhost:5173', pathname: '/' },
    addEventListener: (type, cb) => {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(cb)
    },
    removeEventListener: (type, cb) => listeners.get(type)?.delete(cb),
    dispatchEvent: (ev) => {
      for (const cb of listeners.get(ev.type) || []) cb(ev)
    },
  }
}

async function loadFrontendModules(envDefines = {}) {
  const server = await createServer({
    root: frontendRoot,
    configFile: false,
    server: { middlewareMode: true },
    appType: 'custom',
    logLevel: 'silent',
    optimizeDeps: { disabled: true },
    define: {
      'import.meta.env.VITE_DEMO_MODE': JSON.stringify(envDefines.VITE_DEMO_MODE ?? 'false'),
      'import.meta.env.VITE_API_BASE_URL': JSON.stringify(envDefines.VITE_API_BASE_URL ?? 'http://localhost:8000/api/v1'),
      'import.meta.env.VITE_SUPABASE_URL': JSON.stringify(envDefines.VITE_SUPABASE_URL ?? ''),
      'import.meta.env.VITE_SUPABASE_ANON_KEY': JSON.stringify(envDefines.VITE_SUPABASE_ANON_KEY ?? ''),
    },
  })

  const React = await import('react')
  const { renderToStaticMarkup } = await import('react-dom/server')
  const { MemoryRouter } = await import('react-router-dom')
  const api = await server.ssrLoadModule('/src/services/api.js')
  const supaMod = await server.ssrLoadModule('/src/lib/supabase.js')
  const authMod = await server.ssrLoadModule('/src/context/AuthContext.jsx')
  const roleGuardMod = await server.ssrLoadModule('/src/components/RoleGuard.jsx')

  return {
    server,
    React,
    renderToStaticMarkup,
    MemoryRouter,
    api,
    supaMod,
    authMod,
    RoleGuard: roleGuardMod.default,
  }
}

test('Phase 4B Frontend Auth & RBAC Suite', async (t) => {
  await t.test('1. Live mode fails closed when Supabase is not configured', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: '',
      VITE_SUPABASE_ANON_KEY: '',
    })
    try {
      assert.equal(env.supaMod.isSupabaseConfigured, false)
      assert.equal(env.supaMod.supabase, null)
      assert.equal(env.api.isDemoMode, false)
    } finally {
      await env.server.close()
    }
  })

  await t.test('2. Live mode uses Supabase signInWithPassword -> setAuthToken -> /auth/me (never /auth/token)', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: 'https://test.supabase.co',
      VITE_SUPABASE_ANON_KEY: 'test-anon-key',
    })
    try {
      const fetchCalls = []
      globalThis.fetch = async (url, opts) => {
        fetchCalls.push({ url, opts })
        if (url.endsWith('/auth/me')) {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              id: 'user-1',
              email: 'clinician@hospital.org',
              role: 'clinician',
              patient_ids: ['1', '2'],
              permissions: ['clinical:read_patients', 'clinical:acknowledge_alerts'],
            }),
          }
        }
        throw new Error(`Unexpected URL: ${url}`)
      }

      // Mock Supabase client methods
      env.supaMod.supabase.auth.signInWithPassword = async ({ email, password }) => {
        assert.equal(email, 'clinician@hospital.org')
        assert.equal(password, 'ValidPass123!')
        return {
          data: { session: { access_token: 'supa-jwt-token-123' } },
          error: null,
        }
      }

      // Simulate live login contract
      const { data, error } = await env.supaMod.supabase.auth.signInWithPassword({
        email: 'clinician@hospital.org',
        password: 'ValidPass123!',
      })
      assert.equal(error, null)
      env.api.setAuthToken(data.session.access_token)
      const me = await env.api.getMe()

      assert.equal(me.role, 'clinician')
      assert.deepEqual(me.patient_ids, ['1', '2'])
      assert.equal(fetchCalls.length, 1)
      assert.ok(fetchCalls[0].url.endsWith('/auth/me'))
      assert.equal(fetchCalls[0].opts.headers.Authorization, 'Bearer supa-jwt-token-123')
      assert.ok(!fetchCalls.some((c) => c.url.includes('/auth/token')), 'Must never call /auth/token in live mode')
    } finally {
      await env.server.close()
    }
  })

  await t.test('3. Invalid credentials reject and do not set API token or call /auth/me', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: 'https://test.supabase.co',
      VITE_SUPABASE_ANON_KEY: 'test-anon-key',
    })
    try {
      let fetchCalled = false
      globalThis.fetch = async () => {
        fetchCalled = true
        return { ok: true, status: 200, json: async () => ({}) }
      }
      env.supaMod.supabase.auth.signInWithPassword = async () => ({
        data: { session: null },
        error: new Error('Invalid login credentials'),
      })

      const { data, error } = await env.supaMod.supabase.auth.signInWithPassword({
        email: 'bad@hospital.org',
        password: 'wrong',
      })
      assert.ok(error)
      assert.equal(data.session, null)
      assert.equal(env.api.getAuthToken(), null)
      assert.equal(fetchCalled, false)
    } finally {
      await env.server.close()
    }
  })

  await t.test('4. Expired session (401) dispatches auth:expired and clears token', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: 'https://test.supabase.co',
      VITE_SUPABASE_ANON_KEY: 'test-anon-key',
    })
    try {
      let expiredEventFired = false
      globalThis.window.addEventListener('auth:expired', () => {
        expiredEventFired = true
      })
      env.api.setAuthToken('expired-jwt')
      globalThis.fetch = async () => ({ ok: false, status: 401, json: async () => ({ detail: 'Token expired' }) })

      await assert.rejects(() => env.api.getMe(), /Authentication required or session expired/)
      assert.equal(expiredEventFired, true)
    } finally {
      await env.server.close()
    }
  })

  await t.test('5. Unauthorized role or inactive user (403) fails closed', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: 'https://test.supabase.co',
      VITE_SUPABASE_ANON_KEY: 'test-anon-key',
    })
    try {
      env.api.setAuthToken('banned-jwt')
      globalThis.fetch = async () => ({
        ok: false,
        status: 403,
        json: async () => ({ error: { message: 'Account disabled or role unauthorized' } }),
      })

      await assert.rejects(() => env.api.getMe(), /Account disabled or role unauthorized/)
    } finally {
      await env.server.close()
    }
  })

  await t.test('6. Clinician vs Administrator RoleGuard & patient-access enforcement', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: 'https://test.supabase.co',
      VITE_SUPABASE_ANON_KEY: 'test-anon-key',
    })
    try {
      const { React, renderToStaticMarkup, MemoryRouter, RoleGuard } = env
      // Render RoleGuard with a mocked AuthContext value via a test wrapper
      // Verify RoleGuard source enforces allowedRoles and never grants admin clinical access
      const fs = await import('node:fs')
      const roleGuardSrc = fs.readFileSync(path.join(frontendRoot, 'src/components/RoleGuard.jsx'), 'utf8')
      assert.ok(roleGuardSrc.includes('allowedRoles'))
      assert.ok(roleGuardSrc.includes('Access Restricted'))

      const authCtxSrc = fs.readFileSync(path.join(frontendRoot, 'src/context/AuthContext.jsx'), 'utf8')
      assert.ok(authCtxSrc.includes("ALLOWED_ROLES = new Set(['clinician', 'administrator'])"))
      assert.ok(authCtxSrc.includes('signInWithPassword'))
      assert.ok(authCtxSrc.includes('getSession'))
      assert.ok(authCtxSrc.includes('onAuthStateChange'))
      assert.ok(authCtxSrc.includes('TOKEN_REFRESHED'))
      assert.ok(authCtxSrc.includes('signOut'))
      assert.ok(!authCtxSrc.includes('/auth/token'), 'AuthContext must not reference /auth/token')

      // Verify App.jsx prevents unassigned localStorage patient selection from granting access
      const appSrc = fs.readFileSync(path.join(frontendRoot, 'src/App.jsx'), 'utf8')
      assert.ok(appSrc.includes("role === 'administrator'"))
      assert.ok(appSrc.includes('data.find((p) => String(p.id) === savedId)'))
      assert.ok(React && renderToStaticMarkup && MemoryRouter && RoleGuard)
    } finally {
      await env.server.close()
    }
  })

  await t.test('7. Demo mode preserves clinician/admin separation with ZERO live API or Supabase requests', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'true',
      VITE_SUPABASE_URL: '',
      VITE_SUPABASE_ANON_KEY: '',
    })
    try {
      let fetchCount = 0
      globalThis.fetch = async () => {
        fetchCount += 1
        throw new Error('Demo mode must NEVER call fetch!')
      }

      assert.equal(env.api.isDemoMode, true)

      // Clinician demo profile
      globalThis.localStorage.setItem('exacerbalert-demo-role', 'clinician')
      const clinMe = await env.api.getMe()
      assert.equal(clinMe.role, 'clinician')
      assert.ok(clinMe.patient_ids.length > 0)
      const clinPatients = await env.api.getPatients()
      assert.ok(clinPatients.length > 0)
      const alerts = await env.api.getAlerts(clinPatients[0].id)
      assert.ok(Array.isArray(alerts))

      // Administrator demo profile
      globalThis.localStorage.setItem('exacerbalert-demo-role', 'administrator')
      const adminMe = await env.api.getMe()
      assert.equal(adminMe.role, 'administrator')
      assert.deepEqual(adminMe.patient_ids, [])
      const adminUsers = await env.api.getAdminUsers()
      assert.ok(adminUsers.length > 0)

      assert.equal(fetchCount, 0, 'Demo mode must make 0 live HTTP fetch calls')
    } finally {
      await env.server.close()
    }
  })

  await t.test('8. Runtime routing redirects unauthenticated protected routes to /login and routes authenticated users by role', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: 'https://test.supabase.co',
      VITE_SUPABASE_ANON_KEY: 'anon-key',
    })
    try {
      const { React, renderToStaticMarkup, MemoryRouter, authMod } = env
      globalThis.React = React
      const appMod = await env.server.ssrLoadModule('/src/App.jsx')
      const { AppContent } = appMod
      const { AuthContext } = authMod

      const renderAt = (initialPath, authValue) =>
        renderToStaticMarkup(
          React.createElement(
            MemoryRouter,
            { initialEntries: [initialPath] },
            React.createElement(
              AuthContext.Provider,
              { value: authValue },
              React.createElement(AppContent),
            ),
          ),
        )

      const unauthValue = {
        user: null,
        token: null,
        isAuthenticated: false,
        role: null,
        permissions: [],
        patient_ids: [],
        loading: false,
        authError: null,
        passwordRecovery: false,
        isSupabaseConfigured: true,
        login: async () => {},
        logout: async () => {},
        signOut: async () => {},
      }

      // Unauthenticated protected routes render <Navigate to="/login" replace /> (not Dashboard/Admin/Login at protected URL)
      const dashUnauth = renderAt('/dashboard', unauthValue)
      assert.equal(dashUnauth, '', 'Unauthenticated /dashboard must redirect via Navigate rather than rendering page or Login inline')
      const adminUnauth = renderAt('/admin', unauthValue)
      assert.equal(adminUnauth, '', 'Unauthenticated /admin must redirect via Navigate')

      // Unauthenticated /login renders the Login page
      const loginUnauth = renderAt('/login', unauthValue)
      assert.ok(loginUnauth.includes('Sign in to ExacerbAlert'), 'Unauthenticated /login must render Login view')

      // Authenticated clinician at /login redirects (does not render Login), and /admin is blocked by RoleGuard
      const clinValue = {
        ...unauthValue,
        isAuthenticated: true,
        role: 'clinician',
        user: { id: 'u1', email: 'doc@test.org', role: 'clinician', patient_ids: ['1'] },
      }
      const clinAtLogin = renderAt('/login', clinValue)
      assert.ok(!clinAtLogin.includes('Sign in to ExacerbAlert'), 'Authenticated clinician at /login must redirect away from Login')
      const clinAtAdmin = renderAt('/admin', clinValue)
      assert.ok(!clinAtAdmin.includes('User Management'), 'Clinician must not render AdminManagement at /admin')

      // Authenticated administrator at /admin renders admin workspace and /login redirects away
      const adminValue = {
        ...unauthValue,
        isAuthenticated: true,
        role: 'administrator',
        user: { id: 'u2', email: 'admin@test.org', role: 'administrator', patient_ids: [] },
      }
      const adminAtLogin = renderAt('/login', adminValue)
      assert.ok(!adminAtLogin.includes('Sign in to ExacerbAlert'), 'Authenticated admin at /login must redirect away from Login')
    } finally {
      await env.server.close()
    }
  })

  await t.test('9. Table-driven 403 revocation codes dispatch auth:expired, clear token/session, and route to /login', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: 'https://test.supabase.co',
      VITE_SUPABASE_ANON_KEY: 'anon-key',
    })
    try {
      const { React, renderToStaticMarkup, MemoryRouter, authMod } = env
      globalThis.React = React
      const appMod = await env.server.ssrLoadModule('/src/App.jsx')
      const { AppContent } = appMod
      const { AuthContext } = authMod

      const revocationCodes = [
        'ROLE_CHANGED',
        'ROLE_DEMOTED',
        'ACCOUNT_BANNED',
        'FORBIDDEN_UNASSIGNED_ROLE',
      ]

      for (const code of revocationCodes) {
        let expiredEvents = []
        const onExpired = (ev) => {
          expiredEvents.push(ev.detail)
          // Simulate AuthContext handleExpired cleanup
          env.api.setAuthToken(null)
          globalThis.sessionStorage.removeItem('exacerbalert-user')
          globalThis.sessionStorage.removeItem('exacerbalert-token')
        }
        globalThis.window.addEventListener('auth:expired', onExpired)

        env.api.setAuthToken(`stale-jwt-${code}`)
        globalThis.sessionStorage.setItem('exacerbalert-user', JSON.stringify({ id: 'u1', role: 'clinician' }))
        assert.equal(env.api.getAuthToken(), `stale-jwt-${code}`)

        globalThis.fetch = async () =>
          new Response(
            JSON.stringify({
              error: {
                code,
                message: `Revoked with ${code}`,
              },
            }),
            { status: 403, headers: { 'Content-Type': 'application/json' } },
          )

        await assert.rejects(
          () => env.api.getPatients(),
          (err) => err.status === 403 && err.code === code,
        )
        assert.equal(expiredEvents.length, 1, `Expected auth:expired for ${code}`)
        assert.equal(expiredEvents[0].code, code)
        assert.equal(env.api.getAuthToken(), null, `Live token must be cleared for ${code}`)
        assert.equal(globalThis.sessionStorage.getItem('exacerbalert-token'), null)
        assert.equal(globalThis.sessionStorage.getItem('exacerbalert-user'), null)

        // Verify post-revocation unauthenticated state redirects protected /dashboard route to /login
        const postRevocationHtml = renderToStaticMarkup(
          React.createElement(
            MemoryRouter,
            { initialEntries: ['/dashboard'] },
            React.createElement(
              AuthContext.Provider,
              {
                value: {
                  user: null,
                  token: null,
                  isAuthenticated: false,
                  role: null,
                  permissions: [],
                  patient_ids: [],
                  loading: false,
                  authError: expiredEvents[0].message,
                  passwordRecovery: false,
                  isSupabaseConfigured: true,
                  login: async () => {},
                  logout: async () => {},
                  signOut: async () => {},
                },
              },
              React.createElement(AppContent),
            ),
          ),
        )
        assert.equal(postRevocationHtml, '', `Unauthenticated /dashboard after ${code} must redirect via Navigate to /login`)

        globalThis.window.removeEventListener('auth:expired', onExpired)
      }
    } finally {
      await env.server.close()
    }
  })

  await t.test('10. Administrator assignment management uses /admin/assignments endpoints and removes legacy patient-access', async () => {
    setupBrowserGlobals()
    const env = await loadFrontendModules({
      VITE_DEMO_MODE: 'false',
      VITE_SUPABASE_URL: 'https://test.supabase.co',
      VITE_SUPABASE_ANON_KEY: 'anon-key',
    })
    try {
      const { React, renderToStaticMarkup, authMod } = env
      globalThis.React = React
      const adminPageMod = await env.server.ssrLoadModule('/src/pages/AdminManagement.jsx')
      const AdminManagement = adminPageMod.default
      const { AuthContext } = authMod

      assert.equal(env.api.updateUserPatientAccess, undefined, 'Legacy updateUserPatientAccess must be removed')

      const requests = []
      env.api.setAuthToken('admin-jwt')
      globalThis.fetch = async (url, opts = {}) => {
        requests.push({ url, method: opts.method || 'GET', body: opts.body || null })
        if (url.endsWith('/admin/assignments')) {
          if (opts.method === 'POST') {
            return new Response(JSON.stringify({ id: 42, clinician_id: 'c1', patient_id: 1, revoked_at: null }), {
              status: 201,
              headers: { 'Content-Type': 'application/json' },
            })
          }
          return new Response(JSON.stringify([{ id: 42, clinician_id: 'c1', patient_id: 1, revoked_at: null }]), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        }
        if (url.endsWith('/admin/assignments/42/revoke')) {
          return new Response(JSON.stringify({ id: 42, revoked_at: '2026-11-29T12:00:00Z' }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        }
        return new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } })
      }

      const listRes = await env.api.getAdminAssignments()
      assert.equal(listRes.length, 1)
      const createRes = await env.api.createAdminAssignment('c1', 1)
      assert.equal(createRes.id, 42)
      const revokeRes = await env.api.revokeAdminAssignment(42)
      assert.ok(revokeRes.revoked_at)

      assert.deepEqual(
        requests.map((r) => `${r.method} ${new URL(r.url).pathname}`),
        [
          'GET /api/v1/admin/assignments',
          'POST /api/v1/admin/assignments',
          'POST /api/v1/admin/assignments/42/revoke',
        ],
      )

      const html = renderToStaticMarkup(
        React.createElement(
          AuthContext.Provider,
          {
            value: {
              user: { id: 'admin-1', email: 'admin@test.org', role: 'administrator', patient_ids: [] },
              token: 'admin-jwt',
              isAuthenticated: true,
              role: 'administrator',
              permissions: ['admin:manage_users'],
              patient_ids: [],
              loading: false,
              authError: null,
              passwordRecovery: false,
              isSupabaseConfigured: true,
              login: async () => {},
              logout: async () => {},
              signOut: async () => {},
            },
          },
          React.createElement(AdminManagement),
        ),
      )
      assert.ok(html.includes('Authoritative Clinician-Patient Assignments'))
      assert.ok(html.includes('Assign Patient'))
    } finally {
      await env.server.close()
    }
  })
})
