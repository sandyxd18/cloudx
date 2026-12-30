import { useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import Container from '@cloudscape-design/components/container'
import Header from '@cloudscape-design/components/header'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { FieldList } from '../components/Fields.jsx'
import FormPage from '../components/FormPage.jsx'
import useThings from '../components/scaling-groups/useThings.js'
import { initial, missing } from '../utils/loadBalancers.js'
import { groupBody, ruleFields, templateFields } from '../utils/scalingGroups.js'

export default function ScalingGroupCreatePage() {
  const navigate = useNavigate()
  const toast = useToast()
  const things = useThings()
  const [rules, template] = useMemo(() => [ruleFields(things), templateFields(things)], [things])
  const [values, setValues] = useState(() => initial([...ruleFields(), ...templateFields()]))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    const lacks = missing([...rules, ...template], values)
    if (lacks.length) return setError(`Fill in: ${lacks.join(', ')}`)
    setBusy(true); setError('')
    try {
      const group = await api.createScalingGroup(groupBody([...rules, ...template], values))
      toast(`Scaling group ${group.name} created`, 'success')
      navigate(`/scaling-groups/${group.id}`)
    } catch (e) { setError(e.message); setBusy(false) }
  }

  return (
    <FormPage title="Create scaling group" description="A group of equal servers that grows and shrinks with its load" error={error} loading={busy}
      submitText="Create group" submitTestId="asg-create" onCancel={() => navigate('/scaling-groups')} onSubmit={submit}>
      <Container header={<Header variant="h2">The group</Header>}><FieldList fields={rules} values={values} onChange={setValues} /></Container>
      <Container header={<Header variant="h2" description="It can be changed later; new servers then get the new version.">Its servers</Header>}>
        <FieldList fields={template} values={values} onChange={setValues} />
      </Container>
    </FormPage>
  )
}
