import {
  Activity,
  BellRing,
  ChartNoAxesCombined,
  HeartPulse,
  LayoutDashboard,
  LogOut,
  Shield,
  Users,
} from 'lucide-react'
import { NavLink } from 'react-router-dom'
import { useAuth } from '../context/AuthContext'

const clinicalItems = [
  ['/dashboard', LayoutDashboard, 'Overview'],
  ['/patients', Users, 'Patient Profile'],
  ['/monitoring', Activity, 'Sensor Telemetry'],
  ['/predictions', ChartNoAxesCombined, 'Risk Forecasts'],
  ['/alerts', BellRing, 'Clinical Alerts'],
]

const adminItems = [
  ['/admin', Shield, 'User Management'],
]

export default function Sidebar({ collapsed }) {
  const { user, role, logout } = useAuth()

  const isClinician = role === 'clinician'
  const isAdmin = role === 'administrator'

  return (
    <aside className={`sidebar ${collapsed ? 'is-collapsed' : ''}`}>
      {/* Brand */}
      <div className="brand">
        <span className="brand-mark">
          <HeartPulse size={20} />
        </span>
        <span className="brand-title">
          Exacerb<span>Alert</span>
        </span>
      </div>

      {/* Navigation */}
      <nav>
        {isClinician && (
          <>
            <p className="nav-section-label">Clinical Workflow</p>
            {clinicalItems.map(([to, Icon, label]) => (
              <NavLink
                to={to}
                key={to}
                title={collapsed ? label : undefined}
                className={({ isActive }) => (isActive ? 'active' : '')}
              >
                <Icon size={19} className="nav-icon" />
                <span className="nav-text">{label}</span>
              </NavLink>
            ))}
          </>
        )}

        {isAdmin && (
          <>
            <p className="nav-section-label">Administration</p>
            {adminItems.map(([to, Icon, label]) => (
              <NavLink
                to={to}
                key={to}
                title={collapsed ? label : undefined}
                className={({ isActive }) => (isActive ? 'active' : '')}
              >
                <Icon size={19} className="nav-icon" />
                <span className="nav-text">{label}</span>
              </NavLink>
            ))}
          </>
        )}
      </nav>

      {/* Sidebar Footer */}
      <div className="sidebar-footer">
        {user ? (
          <div style={{ marginBottom: '0.75rem', paddingBottom: '0.75rem', borderBottom: '1px solid var(--line, #e2e8f0)' }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '0.25rem' }}>
              <span
                style={{
                  fontSize: '0.7rem',
                  fontWeight: 700,
                  textTransform: 'uppercase',
                  padding: '0.15rem 0.5rem',
                  borderRadius: '4px',
                  background: isAdmin ? 'rgba(13, 148, 136, 0.2)' : 'rgba(59, 130, 246, 0.2)',
                  color: isAdmin ? '#0d9488' : '#2563eb',
                }}
              >
                {role || 'User'}
              </span>
              <button
                onClick={logout}
                title="Sign Out"
                className="icon-button"
                style={{ padding: '4px', height: 'auto', width: 'auto' }}
              >
                <LogOut size={14} />
              </button>
            </div>
            {!collapsed && (
              <div style={{ fontSize: '0.8rem', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {user.email || 'Authenticated'}
              </div>
            )}
          </div>
        ) : null}

        <div className="sidebar-footer-inner" title="Research Prototype · TOLIFE Study">
          <span className="status-dot" />
          <div className="sidebar-footer-text">
            <strong>COPD Study Prototype</strong>
            <small>Not for acute triage</small>
          </div>
        </div>
      </div>
    </aside>
  )
}
