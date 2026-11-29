import { Activity, Eye, EyeOff, HeartPulse, LockKeyhole, Mail, ShieldCheck, UserCheck } from 'lucide-react'
import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useAuth } from '../context/AuthContext'
import { isDemoMode } from '../services/api'

export default function Login() {
  const { login, authError, isSupabaseConfigured } = useAuth()
  const navigate = useNavigate()

  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [loading, setLoading] = useState(false)
  const [localError, setLocalError] = useState('')

  const handleSignIn = async (e) => {
    e?.preventDefault()
    setLocalError('')
    if (!email.trim()) {
      setLocalError('Please enter an email address.')
      return
    }
    if (!isDemoMode && !password) {
      setLocalError('Please enter your password.')
      return
    }
    setLoading(true)
    try {
      const loggedInUser = await login(email.trim(), password)
      navigate(loggedInUser?.role === 'administrator' ? '/admin' : '/dashboard')
    } catch (err) {
      setLocalError(err.message || 'Invalid credentials. Please verify your email and password.')
    } finally {
      setLoading(false)
    }
  }

  const handleQuickLogin = async (role) => {
    setLocalError('')
    setLoading(true)
    try {
      if (role === 'clinician') {
        await login('dr.smith@exacerbalert.org', 'demo-clinician-secret', 'clinician')
        navigate('/dashboard')
      } else {
        await login('admin@exacerbalert.org', 'demo-admin-secret', 'administrator')
        navigate('/admin')
      }
    } catch (err) {
      setLocalError(err.message || 'Quick login failed')
    } finally {
      setLoading(false)
    }
  }

  const displayedError = localError || authError

  return (
    <main className="auth-page">
      <section className="auth-visual" aria-label="ExacerbAlert product information">
        <div className="auth-brand">
          <span className="brand-mark"><HeartPulse /></span>
          <span>Exacerb<span>Alert</span></span>
        </div>
        <div className="auth-visual-copy">
          <p className="eyebrow">COPD EARLY-WARNING SYSTEM</p>
          <h1>Secure access to patient monitoring</h1>
          <p>Review longitudinal telemetry and model-supported risk information in one protected workspace.</p>
        </div>
        <div className="auth-security-list">
          <span><ShieldCheck />Protected clinical workspace</span>
          <span><Activity />Longitudinal monitoring</span>
          <span><LockKeyhole />Role-based session authentication</span>
        </div>
      </section>

      <section className="auth-panel">
        <form className="auth-card" onSubmit={handleSignIn}>
          <p className="eyebrow">WELCOME BACK</p>
          <h2>Sign in to ExacerbAlert</h2>
          <p className="auth-subtitle">Use your authorized clinician or administrator account to continue.</p>

          {isDemoMode && (
            <div className="auth-config-note">
              DEMO / SYNTHETIC DATA MODE ACTIVE: Using fictional records only. Never use for clinical care.
            </div>
          )}
          {!isDemoMode && !isSupabaseConfigured && (
            <div className="auth-config-note">
              Authentication is unavailable. Add VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY to the frontend environment.
            </div>
          )}

          <label className="auth-field">
            <span>Email address</span>
            <div>
              <Mail />
              <input
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                autoComplete="email"
                placeholder="name@hospital.org"
              />
            </div>
          </label>

          <label className="auth-field">
            <span>Password</span>
            <div>
              <LockKeyhole />
              <input
                type={showPassword ? 'text' : 'password'}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="current-password"
                placeholder="Enter your password"
              />
              <button
                type="button"
                onClick={() => setShowPassword(!showPassword)}
                aria-label={showPassword ? 'Hide password' : 'Show password'}
              >
                {showPassword ? <EyeOff /> : <Eye />}
              </button>
            </div>
          </label>

          {displayedError && <div className="auth-message error">{displayedError}</div>}

          <button
            className="auth-submit"
            type="submit"
            disabled={loading || (!isDemoMode && !isSupabaseConfigured)}
          >
            {loading ? 'Authenticating...' : 'Sign in'}
          </button>

          {isDemoMode && (
            <div style={{ marginTop: '1.5rem', paddingTop: '1.25rem', borderTop: '1px solid var(--line, #e2e8f0)' }}>
              <p className="eyebrow" style={{ textAlign: 'center', marginBottom: '0.75rem' }}>
                QUICK ROLE DEMO
              </p>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
                <button
                  type="button"
                  className="button"
                  onClick={() => handleQuickLogin('clinician')}
                  disabled={loading}
                  style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '0.5rem', fontSize: '0.85rem' }}
                >
                  <UserCheck size={16} />
                  <span>Dr. Smith (Clinician — Patients 1–5)</span>
                </button>
                <button
                  type="button"
                  className="button"
                  onClick={() => handleQuickLogin('administrator')}
                  disabled={loading}
                  style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '0.5rem', fontSize: '0.85rem' }}
                >
                  <ShieldCheck size={16} />
                  <span>System Admin (Administrator)</span>
                </button>
              </div>
            </div>
          )}
        </form>
        <p className="auth-footer">Research prototype · Not for emergency care or diagnostic use</p>
      </section>
    </main>
  )
}
