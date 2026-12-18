import { CheckCircle2, PlusCircle, RefreshCw, ShieldCheck, Users, XCircle } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useAuth } from '../context/AuthContext'
import {
  createAdminAssignment,
  getAdminAssignments,
  getAdminUsers,
  revokeAdminAssignment,
  updateUserRole,
} from '../services/api'

export default function AdminManagement() {
  const { user } = useAuth()
  const [users, setUsers] = useState([])
  const [assignments, setAssignments] = useState([])
  const [loading, setLoading] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [actionSuccess, setActionSuccess] = useState('')
  const [selectedClinicianId, setSelectedClinicianId] = useState('')
  const [patientIdInput, setPatientIdInput] = useState('')

  const loadRoster = async () => {
    setLoading(true)
    setError('')
    try {
      const [userData, assignmentData] = await Promise.all([
        getAdminUsers(),
        getAdminAssignments(),
      ])
      setUsers(userData)
      setAssignments(assignmentData)
      const firstClinician = userData.find((u) => u.role === 'clinician')
      setSelectedClinicianId((prev) => prev || firstClinician?.id || '')
    } catch (err) {
      setError(err.message || 'Failed to load user roster and assignments.')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    loadRoster()
  }, [])

  const usersById = useMemo(() => {
    const map = new Map()
    for (const u of users) {
      map.set(u.id, u)
    }
    return map
  }, [users])

  const activeAssignmentsByClinician = useMemo(() => {
    const map = new Map()
    for (const a of assignments) {
      if (a.revoked_at) continue
      if (!map.has(a.clinician_id)) {
        map.set(a.clinician_id, [])
      }
      map.get(a.clinician_id).push(a.patient_id)
    }
    return map
  }, [assignments])

  const clinicians = useMemo(
    () => users.filter((u) => u.role === 'clinician'),
    [users]
  )

  const handleRoleChange = async (targetUser, newRole) => {
    setError('')
    setActionSuccess('')
    if (targetUser.id === user?.id && newRole !== 'administrator') {
      setError('Self-demotion prevented: Administrators cannot remove their own administrator privileges.')
      return
    }

    try {
      await updateUserRole(targetUser.id, newRole)
      setActionSuccess(`Role for ${targetUser.email || targetUser.id} updated to ${newRole}.`)
      await loadRoster()
    } catch (err) {
      setError(err.message || 'Failed to update user role.')
    }
  }

  const handleCreateAssignment = async (e) => {
    e?.preventDefault()
    setError('')
    setActionSuccess('')

    if (!selectedClinicianId) {
      setError('Please select a clinician account.')
      return
    }
    const parsedPatientId = Number(patientIdInput.trim())
    if (!Number.isInteger(parsedPatientId) || parsedPatientId <= 0) {
      setError('Please enter a valid positive numeric Patient ID.')
      return
    }

    setSubmitting(true)
    try {
      await createAdminAssignment(selectedClinicianId, parsedPatientId)
      const clinicianLabel = usersById.get(selectedClinicianId)?.email || selectedClinicianId
      setActionSuccess(`Assigned Patient #${parsedPatientId} to ${clinicianLabel}.`)
      setPatientIdInput('')
      await loadRoster()
    } catch (err) {
      setError(err.message || 'Failed to create clinician-patient assignment.')
    } finally {
      setSubmitting(false)
    }
  }

  const handleRevokeAssignment = async (assignment) => {
    setError('')
    setActionSuccess('')
    setSubmitting(true)
    try {
      await revokeAdminAssignment(assignment.id)
      const clinicianLabel = usersById.get(assignment.clinician_id)?.email || assignment.clinician_id
      setActionSuccess(`Revoked Patient #${assignment.patient_id} access from ${clinicianLabel}.`)
      await loadRoster()
    } catch (err) {
      setError(err.message || 'Failed to revoke clinician-patient assignment.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="page-container admin-page" style={{ padding: '2rem' }}>
      <header className="page-header" style={{ marginBottom: '1.75rem', display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <p className="eyebrow" style={{ color: 'var(--color-primary, #0d9488)' }}>ADMINISTRATION & SECURITY</p>
          <h1 style={{ fontSize: '1.75rem', margin: '0.25rem 0' }}>User & Access Management</h1>
          <p style={{ color: 'var(--color-text-muted)', margin: 0 }}>
            Manage application roles and enforce authoritative clinician-patient assignments.
          </p>
        </div>
        <button
          className="button"
          onClick={loadRoster}
          disabled={loading}
          style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}
        >
          <RefreshCw size={16} className={loading ? 'animate-spin' : ''} />
          <span>Refresh Roster</span>
        </button>
      </header>

      {/* Security Principles Banner */}
      <div className="card" style={{ marginBottom: '1.5rem', background: 'rgba(13, 148, 136, 0.05)', borderLeft: '4px solid #0d9488' }}>
        <div style={{ display: 'flex', gap: '1rem', alignItems: 'flex-start' }}>
          <ShieldCheck size={24} style={{ color: '#0d9488', flexShrink: 0, marginTop: '2px' }} />
          <div>
            <h3 style={{ margin: '0 0 0.4rem 0', fontSize: '1rem' }}>Administrator RBAC & Least-Privilege Safeguards</h3>
            <ul style={{ margin: 0, paddingLeft: '1.25rem', color: 'var(--color-text-muted)', fontSize: '0.9rem', lineHeight: '1.6' }}>
              <li><strong>Server-controlled roles:</strong> Roles are verified directly against authoritative database account status. Client-editable <code>user_metadata</code> is strictly ignored.</li>
              <li><strong>Authoritative assignments:</strong> Patient access is governed solely by active records in <code>clinician_patient_assignments</code>. Administrators have no automatic clinical patient access.</li>
              <li><strong>Self-demotion protection:</strong> Administrators cannot revoke their own administrator rights.</li>
            </ul>
          </div>
        </div>
      </div>

      {error && (
        <div role="alert" style={{ padding: '0.85rem 1rem', background: 'rgba(225, 29, 72, 0.1)', border: '1px solid rgba(225, 29, 72, 0.2)', borderRadius: '6px', color: '#e11d48', marginBottom: '1.25rem' }}>
          {error}
        </div>
      )}

      {actionSuccess && (
        <div style={{ padding: '0.85rem 1rem', background: 'rgba(16, 185, 129, 0.1)', border: '1px solid rgba(16, 185, 129, 0.2)', borderRadius: '6px', color: '#059669', marginBottom: '1.25rem', display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
          <CheckCircle2 size={18} />
          <span>{actionSuccess}</span>
        </div>
      )}

      {/* Users Roster */}
      <div className="card" style={{ marginBottom: '1.5rem' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '1.25rem' }}>
          <h2 style={{ fontSize: '1.15rem', margin: 0, display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            <Users size={20} />
            <span>Registered Accounts ({users.length})</span>
          </h2>
        </div>

        {loading ? (
          <p style={{ color: 'var(--color-text-muted)' }}>Loading user roster...</p>
        ) : users.length === 0 ? (
          <p style={{ color: 'var(--color-text-muted)' }}>No user accounts found.</p>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: '0.9rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--color-border)', color: 'var(--color-text-muted)' }}>
                  <th style={{ padding: '0.75rem 0.5rem' }}>User / Email</th>
                  <th style={{ padding: '0.75rem 0.5rem' }}>Role</th>
                  <th style={{ padding: '0.75rem 0.5rem' }}>Active Database Assignments</th>
                  <th style={{ padding: '0.75rem 0.5rem', textAlign: 'right' }}>Status</th>
                </tr>
              </thead>
              <tbody>
                {users.map((u) => {
                  const isCurrent = u.id === user?.id
                  const activePids = activeAssignmentsByClinician.get(u.id) || []
                  return (
                    <tr key={u.id} style={{ borderBottom: '1px solid var(--color-border)' }}>
                      <td style={{ padding: '0.85rem 0.5rem' }}>
                        <div style={{ fontWeight: 600 }}>{u.email || 'Unregistered Email'}</div>
                        <div style={{ fontSize: '0.75rem', color: 'var(--color-text-muted)', fontFamily: 'monospace' }}>
                          {u.id} {isCurrent && <span style={{ color: '#0d9488', fontWeight: 600 }}>(You)</span>}
                        </div>
                      </td>
                      <td style={{ padding: '0.85rem 0.5rem' }}>
                        <select
                          value={u.role || ''}
                          onChange={(e) => handleRoleChange(u, e.target.value)}
                          disabled={isCurrent}
                          title={isCurrent ? 'Self-demotion disabled' : 'Change role'}
                          style={{
                            padding: '0.35rem 0.65rem',
                            borderRadius: '6px',
                            border: '1px solid var(--color-border)',
                            background: u.role === 'administrator' ? 'rgba(13, 148, 136, 0.1)' : 'rgba(59, 130, 246, 0.1)',
                            color: u.role === 'administrator' ? '#0d9488' : '#2563eb',
                            fontWeight: 600,
                            fontSize: '0.85rem',
                          }}
                        >
                          <option value="clinician">Clinician</option>
                          <option value="administrator">Administrator</option>
                        </select>
                      </td>
                      <td style={{ padding: '0.85rem 0.5rem' }}>
                        <span style={{ color: activePids.length ? 'var(--color-text)' : 'var(--color-text-muted)' }}>
                          {activePids.length
                            ? `[Patients ${activePids.join(', ')}]`
                            : '(None assigned — Deny by default)'}
                        </span>
                      </td>
                      <td style={{ padding: '0.85rem 0.5rem', textAlign: 'right' }}>
                        <span style={{ fontSize: '0.8rem', color: 'var(--color-text-muted)' }}>
                          {u.created_at ? new Date(u.created_at).toLocaleDateString() : 'Active'}
                        </span>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Authoritative Clinician-Patient Assignments */}
      <div className="card">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '1.25rem', flexWrap: 'wrap', gap: '1rem' }}>
          <h2 style={{ fontSize: '1.15rem', margin: 0 }}>
            Authoritative Clinician-Patient Assignments ({assignments.filter((a) => !a.revoked_at).length} active)
          </h2>

          <form onSubmit={handleCreateAssignment} style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', flexWrap: 'wrap' }}>
            <select
              aria-label="Select clinician"
              value={selectedClinicianId}
              onChange={(e) => setSelectedClinicianId(e.target.value)}
              style={{
                padding: '0.4rem 0.65rem',
                borderRadius: '6px',
                border: '1px solid var(--color-border)',
                fontSize: '0.85rem',
              }}
            >
              {clinicians.length === 0 ? (
                <option value="">No clinicians available</option>
              ) : (
                clinicians.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.email || c.id}
                  </option>
                ))
              )}
            </select>
            <input
              type="number"
              min="1"
              step="1"
              aria-label="Patient ID"
              value={patientIdInput}
              onChange={(e) => setPatientIdInput(e.target.value)}
              placeholder="Patient ID (e.g. 1)"
              style={{
                padding: '0.4rem 0.6rem',
                borderRadius: '6px',
                border: '1px solid var(--color-border)',
                fontSize: '0.85rem',
                width: '150px',
              }}
            />
            <button
              type="submit"
              className="button button-primary"
              disabled={submitting || clinicians.length === 0}
              style={{ display: 'flex', alignItems: 'center', gap: '0.35rem', padding: '0.4rem 0.8rem', fontSize: '0.85rem' }}
            >
              <PlusCircle size={15} />
              <span>Assign Patient</span>
            </button>
          </form>
        </div>

        {loading ? (
          <p style={{ color: 'var(--color-text-muted)' }}>Loading assignments...</p>
        ) : assignments.length === 0 ? (
          <p style={{ color: 'var(--color-text-muted)' }}>No clinician-patient assignments recorded.</p>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: '0.9rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--color-border)', color: 'var(--color-text-muted)' }}>
                  <th style={{ padding: '0.75rem 0.5rem' }}>ID</th>
                  <th style={{ padding: '0.75rem 0.5rem' }}>Clinician</th>
                  <th style={{ padding: '0.75rem 0.5rem' }}>Patient ID</th>
                  <th style={{ padding: '0.75rem 0.5rem' }}>State</th>
                  <th style={{ padding: '0.75rem 0.5rem', textAlign: 'right' }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {assignments.map((a) => {
                  const clinicianUser = usersById.get(a.clinician_id)
                  const isActive = !a.revoked_at
                  return (
                    <tr key={a.id} style={{ borderBottom: '1px solid var(--color-border)' }}>
                      <td style={{ padding: '0.75rem 0.5rem', fontFamily: 'monospace' }}>#{a.id}</td>
                      <td style={{ padding: '0.75rem 0.5rem' }}>
                        <div>{clinicianUser?.email || a.clinician_id}</div>
                        <div style={{ fontSize: '0.75rem', color: 'var(--color-text-muted)', fontFamily: 'monospace' }}>
                          {a.clinician_id}
                        </div>
                      </td>
                      <td style={{ padding: '0.75rem 0.5rem', fontWeight: 600 }}>Patient #{a.patient_id}</td>
                      <td style={{ padding: '0.75rem 0.5rem' }}>
                        <span
                          style={{
                            padding: '0.2rem 0.55rem',
                            borderRadius: '999px',
                            fontSize: '0.75rem',
                            fontWeight: 600,
                            background: isActive ? 'rgba(16, 185, 129, 0.12)' : 'rgba(100, 116, 139, 0.15)',
                            color: isActive ? '#059669' : 'var(--color-text-muted)',
                          }}
                        >
                          {isActive ? 'Active' : 'Revoked'}
                        </span>
                      </td>
                      <td style={{ padding: '0.75rem 0.5rem', textAlign: 'right' }}>
                        {isActive ? (
                          <button
                            className="button"
                            disabled={submitting}
                            onClick={() => handleRevokeAssignment(a)}
                            style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', padding: '0.3rem 0.65rem', fontSize: '0.8rem', color: '#e11d48' }}
                          >
                            <XCircle size={14} />
                            <span>Revoke</span>
                          </button>
                        ) : (
                          <span style={{ fontSize: '0.75rem', color: 'var(--color-text-muted)' }}>
                            Revoked {new Date(a.revoked_at).toLocaleDateString()}
                          </span>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  )
}
