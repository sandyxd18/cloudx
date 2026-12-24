import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import { useAuth } from '../../context.jsx'
import { shortId } from '../common.jsx'

/** A Select over plain values. */
export function Pick({ value, options, onChange, ...rest }) {
  return <Select selectedOption={options.find(o => o.value === value) || (value ? { value, label: value } : null)} options={options}
    onChange={({ detail }) => onChange(detail.selectedOption.value)} {...rest} />
}

export function Text({ value, onChange, ...rest }) {
  return <Input value={value} onChange={({ detail }) => onChange(detail.value)} {...rest} />
}

/** name(id) of a project, and whether the caller sees more than their own. */
export function useProjects() {
  const { user, projects } = useAuth()
  const names = Object.fromEntries((projects || []).map(p => [p.id, p.name]))
  return {
    isAdmin: user?.role === 'admin', domain: user?.role === 'admin' || user?.domain_admin ? (projects || []).find(p => p.id === user.project_id)?.domain_id : undefined,
    many: user?.role === 'admin' || !!user?.domain_admin,
    name: (id) => names[id] || shortId(id, 20), options: (projects || []).map(p => ({ value: p.id, label: p.name, description: p.id })),
  }
}
