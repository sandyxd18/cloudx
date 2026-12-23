import { useEffect, useMemo, useState } from 'react'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import EventLog from '../components/events/EventLog.jsx'
import Webhooks from '../components/events/Webhooks.jsx'
import { typeOptions } from '../utils/events.js'

export default function EventLogsPage() {
  const toast = useToast()
  const [types, setTypes] = useState([])
  useEffect(() => { api.getEventTypes().then(r => setTypes(r.event_types)).catch(e => toast(e.message, 'error')) }, [toast])
  const options = useMemo(() => typeOptions(types), [types])
  return (
    <ContentLayout header={<Header variant="h1" description="The event log of the project, and webhooks that get its events">Events</Header>}>
      <Tabs tabs={[
        { id: 'log', label: 'Event log', content: <EventLog options={options} /> },
        { id: 'webhooks', label: 'Webhooks', content: <Webhooks options={options} /> },
      ]} />
    </ContentLayout>
  )
}
