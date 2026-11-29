import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import { isSupabaseConfigured, supabase } from '../lib/supabase'
import { getMe, isDemoMode, setAuthToken } from '../services/api'

export const AuthContext = createContext(null)

const ALLOWED_ROLES = new Set(['clinician', 'administrator'])

const DEMO_CLINICIAN = {
  id: '550e8400-e29b-41d4-a716-446655440001',
  email: 'dr.smith@exacerbalert.org',
  role: 'clinician',
  patient_ids: ['1', '2', '3', '4', '5'],
  permissions: [
    'clinical:read_patients',
    'clinical:read_measurements',
    'clinical:read_predictions',
    'clinical:read_alerts',
    'clinical:acknowledge_alerts',
  ],
}

const DEMO_ADMIN = {
  id: '550e8400-e29b-41d4-a716-446655440002',
  email: 'admin@exacerbalert.org',
  role: 'administrator',
  patient_ids: [],
  permissions: [
    'admin:manage_users',
    'admin:assign_roles',
    'admin:manage_patient_access',
    'admin:manage_settings',
  ],
}

export function AuthProvider({ children }) {
  const [user, setUser] = useState(() => {
    if (isDemoMode) {
      const savedRole = localStorage.getItem('exacerbalert-demo-role')
      if (savedRole === 'administrator') return DEMO_ADMIN
      if (savedRole === 'clinician') return DEMO_CLINICIAN
      return DEMO_CLINICIAN
    }
    // In live mode, NEVER treat locally cached state as authorization proof.
    // Identity, role, and permissions are strictly derived from Supabase + /api/v1/auth/me.
    return null
  })

  const [token, setTokenState] = useState(null)
  const [loading, setLoading] = useState(!isDemoMode)
  const [authError, setAuthError] = useState(null)
  const [passwordRecovery, setPasswordRecovery] = useState(false)
  const activeTokenRef = useRef(null)

  const clearSessionState = useCallback(() => {
    activeTokenRef.current = null
    setUser(null)
    setTokenState(null)
    setAuthToken(null)
    if (typeof window !== 'undefined') {
      sessionStorage.removeItem('exacerbalert-user')
      sessionStorage.removeItem('exacerbalert-token')
    }
  }, [])

  const logout = useCallback(async () => {
    clearSessionState()
    setAuthError(null)
    setPasswordRecovery(false)
    if (isDemoMode) {
      if (typeof window !== 'undefined') {
        localStorage.removeItem('exacerbalert-demo-role')
      }
      return
    }
    if (supabase) {
      await supabase.auth.signOut().catch(() => {})
    }
  }, [clearSessionState])

  const verifyAndLoadProfile = useCallback(
    async (accessToken) => {
      if (!accessToken) {
        clearSessionState()
        throw new Error('Authentication failed: missing access token.')
      }

      setAuthToken(accessToken)
      try {
        const profile = await getMe()
        if (!profile || !ALLOWED_ROLES.has(profile.role)) {
          const roleErr = new Error(
            'Access denied: account role is not authorized for this clinical workspace.'
          )
          roleErr.status = 403
          throw roleErr
        }

        activeTokenRef.current = accessToken
        setTokenState(accessToken)
        setUser(profile)
        setAuthError(null)
        if (typeof window !== 'undefined') {
          sessionStorage.setItem('exacerbalert-user', JSON.stringify(profile))
        }
        return profile
      } catch (err) {
        clearSessionState()
        if (supabase) {
          await supabase.auth.signOut().catch(() => {})
        }
        const message = err?.message || 'Session verification failed.'
        setAuthError(message)
        throw err
      }
    },
    [clearSessionState]
  )

  useEffect(() => {
    const handleExpired = (ev) => {
      clearSessionState()
      setAuthError(ev?.detail?.message || 'Your session has expired. Please sign in again.')
      if (!isDemoMode && supabase) {
        supabase.auth.signOut().catch(() => {})
      }
    }
    window.addEventListener('auth:expired', handleExpired)
    return () => window.removeEventListener('auth:expired', handleExpired)
  }, [clearSessionState])

  useEffect(() => {
    if (isDemoMode) {
      setAuthToken(null)
      if (typeof window !== 'undefined') {
        sessionStorage.removeItem('exacerbalert-user')
        sessionStorage.removeItem('exacerbalert-token')
      }
      setLoading(false)
      return
    }

    if (!isSupabaseConfigured || !supabase) {
      clearSessionState()
      setLoading(false)
      return
    }

    let isMounted = true

    supabase.auth
      .getSession()
      .then(async ({ data, error }) => {
        if (!isMounted) return
        if (error) {
          clearSessionState()
          setAuthError(error.message)
          return
        }
        const accessToken = data?.session?.access_token
        if (accessToken) {
          try {
            await verifyAndLoadProfile(accessToken)
          } catch {
            // verifyAndLoadProfile already cleared session and recorded authError
          }
        } else {
          clearSessionState()
        }
      })
      .finally(() => {
        if (isMounted) setLoading(false)
      })

    const { data: authListener } = supabase.auth.onAuthStateChange(async (event, session) => {
      if (!isMounted) return

      if (event === 'PASSWORD_RECOVERY') {
        setPasswordRecovery(true)
        return
      }

      if (event === 'SIGNED_OUT' || !session?.access_token) {
        clearSessionState()
        setPasswordRecovery(false)
        setLoading(false)
        return
      }

      if (event === 'TOKEN_REFRESHED' || event === 'SIGNED_IN') {
        const nextToken = session.access_token
        if (event === 'TOKEN_REFRESHED' || nextToken !== activeTokenRef.current) {
          try {
            await verifyAndLoadProfile(nextToken)
          } catch {
            // verifyAndLoadProfile already handled cleanup and authError
          }
        }
      }
    })

    return () => {
      isMounted = false
      authListener?.subscription?.unsubscribe()
    }
  }, [clearSessionState, verifyAndLoadProfile])

  const login = async (email, password, requestedRole = 'clinician') => {
    setAuthError(null)
    if (isDemoMode) {
      const demoUser =
        requestedRole === 'administrator' || email?.toLowerCase().includes('admin')
          ? DEMO_ADMIN
          : DEMO_CLINICIAN
      setUser(demoUser)
      if (typeof window !== 'undefined') {
        localStorage.setItem('exacerbalert-demo-role', demoUser.role)
      }
      return demoUser
    }

    if (!isSupabaseConfigured || !supabase) {
      const configErr = new Error(
        'Authentication is unavailable. Configure VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY.'
      )
      setAuthError(configErr.message)
      throw configErr
    }

    const { data, error } = await supabase.auth.signInWithPassword({ email, password })
    if (error) {
      setAuthError(error.message || 'Invalid authentication credentials.')
      throw error
    }

    const accessToken = data?.session?.access_token
    if (!accessToken) {
      const tokenErr = new Error('Authentication succeeded without a valid access token.')
      setAuthError(tokenErr.message)
      throw tokenErr
    }

    return verifyAndLoadProfile(accessToken)
  }

  const switchRole = async (newRole) => {
    if (isDemoMode) {
      const nextUser = newRole === 'administrator' ? DEMO_ADMIN : DEMO_CLINICIAN
      setUser(nextUser)
      if (typeof window !== 'undefined') {
        localStorage.setItem('exacerbalert-demo-role', nextUser.role)
      }
      return nextUser
    }
    throw new Error('Role switching is disabled in live mode. Please log in with authorized credentials.')
  }

  return (
    <AuthContext.Provider
      value={{
        user,
        token,
        isAuthenticated: !!user,
        role: user?.role || null,
        permissions: user?.permissions || [],
        patient_ids: user?.patient_ids || [],
        loading,
        authError,
        passwordRecovery,
        isSupabaseConfigured,
        login,
        logout,
        signOut: logout,
        switchRole,
        switchDemoRole: switchRole,
      }}
    >
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  const context = useContext(AuthContext)
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider')
  }
  return context
}
