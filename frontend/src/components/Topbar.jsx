import {
  CircleHelp,
  LockKeyhole,
  LogOut,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  ShieldCheck,
  Sun,
  UserCheck,
  X,
} from 'lucide-react'
import { useState } from 'react'
import { useAuth } from '../context/AuthContext'
import PatientSelector from './PatientSelector'

export default function Topbar({
  patients,
  selectedPatient,
  setSelectedPatient,
  isDemoMode,
  isDark,
  setIsDark,
  isSidebarCollapsed,
  setIsSidebarCollapsed,
}) {
  const { user, role, switchRole, switchDemoRole, logout } = useAuth()
  const [panel, setPanel] = useState(null)

  const content =
    panel === 'security'
      ? {
          title: 'Privacy & Security Protocol',
          icon: <LockKeyhole />,
          body: 'Protected with Supabase Auth and FastAPI ES256 asymmetric signature verification. Least privilege is enforced: Clinicians only access assigned cohorts, and Administrators manage user roles without direct clinical record access.',
        }
      : {
          title: 'About ExacerbAlert Clinical System',
          icon: <CircleHelp />,
          body: 'ExacerbAlert is a context-aware clinical decision support system for COPD early exacerbation detection. Choose a patient, review telemetry, and inspect model-supported predictions and clinical alerts.',
        }

  const isClinician = role === 'clinician'
  const isAdmin = role === 'administrator'

  return (
    <>
      <header className="topbar">
        <div className="topbar-left">
          <button
            className="icon-button sidebar-toggle"
            onClick={() => setIsSidebarCollapsed(!isSidebarCollapsed)}
            aria-label={isSidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            title={isSidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          >
            {isSidebarCollapsed ? <PanelLeftOpen size={18} /> : <PanelLeftClose size={18} />}
          </button>
          <div className="topbar-title-block">
            <span className="eyebrow">COPD CONTEXT-AWARE SYSTEM</span>
            <h1>{isAdmin ? 'System Administration' : 'Patient Monitoring & Early Warning'}</h1>
          </div>
        </div>

        <div className="topbar-actions">
          {user && (
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
              {isDemoMode && <span className="demo-badge">TOLIFE Demo Data</span>}
              {isDemoMode ? (
                <button
                  className="button"
                  onClick={() => (switchRole || switchDemoRole)(isAdmin ? 'clinician' : 'administrator')}
                  style={{
                    padding: '0.3rem 0.65rem',
                    fontSize: '0.8rem',
                    display: 'flex',
                    alignItems: 'center',
                    gap: '0.35rem',
                    borderRadius: '20px',
                  }}
                  title="Click to toggle active application role (Demo mode only)"
                >
                  <UserCheck size={14} />
                  <span>
                    Role: <strong>{isAdmin ? 'Administrator' : 'Clinician'}</strong>
                  </span>
                </button>
              ) : (
                <span
                  style={{
                    padding: '0.3rem 0.65rem',
                    fontSize: '0.8rem',
                    display: 'flex',
                    alignItems: 'center',
                    gap: '0.35rem',
                    borderRadius: '20px',
                    border: '1px solid var(--line, #e2e8f0)',
                    background: 'var(--surface-subtle, rgba(0,0,0,0.03))',
                  }}
                  title="Verified role derived from active session"
                >
                  <UserCheck size={14} />
                  <span>
                    Role: <strong>{isAdmin ? 'Administrator' : 'Clinician'}</strong>
                  </span>
                </span>
              )}
            </div>
          )}

          {isClinician ? (
            <PatientSelector
              patients={patients}
              selected={selectedPatient}
              onChange={setSelectedPatient}
            />
          ) : (
            <span
              style={{
                fontSize: '0.8rem',
                color: 'var(--muted, #64748b)',
                padding: '0.4rem 0.75rem',
                border: '1px dashed var(--line, #cbd5e1)',
                borderRadius: '6px',
              }}
            >
              Admin View (Clinical data restricted)
            </span>
          )}

          <div className="topbar-divider" />

          <button
            className="icon-button theme-toggle"
            onClick={() => setIsDark(!isDark)}
            aria-label={`Switch to ${isDark ? 'light' : 'dark'} mode`}
            title={`Switch to ${isDark ? 'light' : 'dark'} mode`}
          >
            {isDark ? <Sun size={17} /> : <Moon size={17} />}
          </button>
          <button
            className="icon-button"
            onClick={() => setPanel('security')}
            aria-label="Privacy and security"
            title="Privacy and security"
          >
            <ShieldCheck size={17} />
          </button>
          <button
            className="icon-button"
            onClick={() => setPanel('help')}
            aria-label="Clinical decision support info"
            title="System documentation"
          >
            <CircleHelp size={17} />
          </button>
          {user && (
            <button
              className="icon-button logout-button"
              onClick={logout}
              aria-label={`Sign out ${user.email || ''}`}
              title="Sign out"
            >
              <LogOut size={17} />
            </button>
          )}
        </div>
      </header>

      {panel && (
        <div className="modal-backdrop" role="presentation" onClick={() => setPanel(null)}>
          <section
            className="info-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="panel-title"
            onClick={(e) => e.stopPropagation()}
          >
            <button className="modal-close" onClick={() => setPanel(null)} aria-label="Close panel">
              <X size={18} />
            </button>
            <div className="modal-icon">{content.icon}</div>
            <p className="eyebrow">EXACERBALERT RESEARCH PROTOCOL</p>
            <h2 id="panel-title">{content.title}</h2>
            <p>{content.body}</p>
            <button className="modal-action" onClick={() => setPanel(null)}>
              Dismiss
            </button>
          </section>
        </div>
      )}
    </>
  )
}
