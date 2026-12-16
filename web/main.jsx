import React, { useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  AlertCircle, ArrowDown, ArrowLeft, ArrowRight, ArrowUpRight, BookOpen, CheckCircle2,
  ChevronDown, ChevronLeft, ChevronRight, CircleHelp, CloudUpload, Columns2,
  FileImage, FileSpreadsheet, FileText, FolderOpen, History, House, Layers3, ListChecks, Menu,
  Moon, Plus, RotateCcw, ScanText, Search, Settings, ShieldCheck, Sun, Trash2, X, XCircle,
} from 'lucide-react'
import './style.css'

const nav = [
  ['overview', 'Overview', House], ['documents', 'Documents', FolderOpen],
  ['processing', 'Processing', Layers3], ['review', 'Review Queue', ListChecks],
  ['compare', 'Compare', Columns2], ['search', 'Search', Search], ['settings', 'Settings', Settings],
]
const labels = {
  queued: 'Queued', processing: 'Processing', completed: 'Completed', needs_review: 'Needs review',
  partial: 'Partial', failed: 'Failed', matched: 'Matched', mismatch: 'Mismatch',
  unmatched: 'Unmatched', ambiguous: 'Ambiguous',
}
const fields = [
  ['number', 'Invoice number'], ['date', 'Invoice date'], ['supplier', 'Supplier'],
  ['customer', 'Customer'], ['subtotal', 'Subtotal'], ['tax', 'Tax'], ['total', 'Total'],
  ['currency', 'Currency'], ['discount', 'Discount'], ['shipping', 'Shipping'],
]
const itemFields = ['description', 'quantity', 'unit_price', 'amount']
const fileTypes = '.pdf,.jpg,.jpeg,.png,.tif,.tiff,.xlsx,.xls,.csv'
const apiBase = (import.meta.env.VITE_API_BASE_URL || '').replace(/\/+$/, '') + '/api'
const dateLabel = (value) => value ? new Intl.DateTimeFormat('en', { dateStyle: 'medium' })
  .format(new Date(value.replace(' ', 'T') + (/(?:Z|[+-]\d\d:\d\d)$/.test(value) ? '' : 'Z'))) : '—'
const confidenceHint = {
  high: 'Rules and the LLM extracted the same value from the source',
  medium: 'One extractor found this value in the source',
  low: 'Extractors disagree. Check the source.',
  manual: 'Corrected by a reviewer',
}
const fieldLabel = (field) => fields.find(([key]) => key === field)?.[1] ?? field.replaceAll('_', ' ')
const authHeaders = () => {
  const token = sessionStorage.getItem('doculens-token')
  return token ? { Authorization: 'Bearer ' + token } : {}
}

async function api(path, options = {}) {
  const response = await fetch(apiBase + path, { ...options, headers: { ...authHeaders(), ...options.headers } })
  if (!response.ok) {
    const error = await response.json().catch(() => ({}))
    if (response.status === 401) window.dispatchEvent(new Event('workspace-locked'))
    throw new Error(typeof error.detail === 'string' ? error.detail : 'Request failed. Check the values and try again.')
  }
  return response.json()
}

const json = (method, body) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })

function useLoad(path, refresh = 0, period = 0) {
  const [state, setState] = useState({ data: null, error: '', loading: true })
  useEffect(() => {
    if (!path) {
      setState({ data: null, error: '', loading: false })
      return
    }
    let live = true
    let timer
    setState((old) => ({ ...old, loading: true, error: '' }))
    async function get() {
      try {
        const data = await api(path)
        if (live) setState({ data, error: '', loading: false })
      } catch (error) {
        if (live) setState((old) => ({ data: old.data, error: error.message, loading: false }))
      }
      if (period && live) timer = setTimeout(get, period)
    }
    get()
    return () => { live = false; clearTimeout(timer) }
  }, [path, refresh, period])
  return state
}

function Badge({ status }) {
  return <span className={'badge ' + status}><i />{labels[status] || status}</span>
}

function FileIcon({ kind }) {
  const Icon = ['xlsx', 'xls', 'csv'].includes(kind) ? FileSpreadsheet : kind === 'pdf' ? FileText : FileImage
  return <span className={'file-icon ' + kind}><Icon size={17} strokeWidth={1.8} /></span>
}

function ErrorText({ error }) {
  return error ? <div className="error" role="alert"><AlertCircle size={16} />{error}</div> : null
}

function Empty({ title, text, icon: Icon = FileText, children }) {
  return <div className="empty"><div className="empty-icon"><Icon size={21} /></div><strong>{title}</strong>
    {text && <span>{text}</span>}{children}</div>
}

function PanelHeading({ title, subtitle, children }) {
  return <div className="panel-heading"><div><h2>{title}</h2>{subtitle && <p>{subtitle}</p>}</div>{children}</div>
}

function Pages({ offset, total, limit, setOffset }) {
  if (total <= limit) return null
  return <div className="pagination"><span>{offset + 1}–{Math.min(offset + limit, total)} of {total}</span>
    <button className="icon-button" aria-label="Previous page" disabled={offset === 0} onClick={() => setOffset(offset - limit)}><ChevronLeft size={17} /></button>
    <button className="icon-button" aria-label="Next page" disabled={offset + limit >= total} onClick={() => setOffset(offset + limit)}><ChevronRight size={17} /></button>
  </div>
}

function Upload({ changed }) {
  const field = useRef(null)
  const [dragging, setDragging] = useState(false)
  const [busy, setBusy] = useState(false)
  const [items, setItems] = useState([])
  const [error, setError] = useState('')
  async function upload(files) {
    if (busy || !files.length) return
    setBusy(true)
    setError('')
    setItems([])
    const data = new FormData()
    for (const file of files) data.append('files', file)
    try {
      const response = await api('/documents', { method: 'POST', body: data })
      setItems(response.items)
      changed()
    } catch (error) {
      setError(error.message)
    } finally {
      setBusy(false)
      if (field.current) field.current.value = ''
    }
  }
  return <section className="panel upload-panel">
    <PanelHeading title="Upload documents" subtitle="Add files to extract, validate, and search." />
    <div className={'dropzone ' + (dragging ? 'dragging' : '')} onDragOver={(event) => { event.preventDefault(); setDragging(true) }}
      onDragLeave={() => setDragging(false)} onDrop={(event) => { event.preventDefault(); setDragging(false); upload(event.dataTransfer.files) }}>
      <div className="upload-icon"><CloudUpload size={28} strokeWidth={1.7} /></div>
      <strong>{busy ? 'Uploading files…' : 'Drag and drop documents here'}</strong>
      <span>PDF, JPG, PNG, TIFF, XLSX, XLS, CSV</span>
      <button className="button primary" disabled={busy} onClick={() => field.current.click()}><Plus size={16} />Browse files</button>
      <input ref={field} type="file" aria-label="Upload documents" accept={fileTypes} multiple hidden onChange={(event) => upload(event.target.files)} />
    </div>
    <ErrorText error={error} />
    {items.length > 0 && <ul className="upload-results" aria-live="polite">
      {items.map((item, index) => <li key={index}><span>{item.name}</span>
        <small>{item.error || (item.status === 'duplicate' ? 'Already uploaded' : 'Queued')}</small></li>)}
    </ul>}
  </section>
}

function ActivityChart({ data }) {
  const max = Math.max(4, ...data.map((day) => Math.max(day.received, day.processed)))
  const top = Math.ceil(max / 4) * 4
  return <section className="panel chart-panel">
    <PanelHeading title="Processing activity" subtitle="Uploads and processed documents" >
      <span className="period">Last 7 days <ChevronDown size={14} /></span>
    </PanelHeading>
    <div className="chart" aria-label="Seven-day uploads and processing chart">
      <div className="gridlines">{[4, 3, 2, 1, 0].map((n) => <div key={n}><span>{top * n / 4}</span><i /></div>)}</div>
      <div className="bar-groups">{data.map((day) => <div className="bar-group" key={day.day}
        title={day.day + ' · ' + day.received + ' uploaded · ' + day.processed + ' processed'}>
        <div className="bars"><i style={{ height: 100 * day.received / top + '%' }} /><i style={{ height: 100 * day.processed / top + '%' }} /></div>
        <span>{new Intl.DateTimeFormat('en', { weekday: 'short', timeZone: 'UTC' }).format(new Date(day.day))}</span>
      </div>)}</div>
    </div>
    <div className="legend"><span><i />Uploaded</span><span><i />Processed</span></div>
  </section>
}

function DocumentTable({ items, open, retry, recent = false, loading }) {
  if (!items.length) return <Empty title={loading ? 'Loading documents…' : 'No documents here yet'}
    text={loading ? '' : recent ? 'Uploaded files will appear here.' : 'Documents will appear here when they match this view.'} icon={FolderOpen} />
  return <div className="table-scroll"><table><thead><tr>
    <th>Document <ArrowDown size={12} /></th><th>Format</th><th>Status</th><th>Uploaded</th><th className="actions">Action</th>
  </tr></thead><tbody>
    {items.map((item) => <tr key={item.id}>
      <td><button className="file-cell" onClick={() => open(item.id)}><FileIcon kind={item.kind} /><span><strong>{item.name}</strong>
        <small>{item.total ? item.total.toLocaleString() + (['xlsx', 'xls', 'csv'].includes(item.kind) ? ' rows' : ' pages') : Math.max(1, Math.round(item.size / 1024)) + ' KB'}
          {item.invoice_count > 0 && ' · ' + item.invoice_count.toLocaleString() + (item.invoice_count === 1 ? ' invoice' : ' invoices')}</small>
      </span></button></td>
      <td><span className="format">{item.kind.toUpperCase()}</span></td>
      <td><Badge status={item.status} />
        {item.status === 'processing' && <div className="progress-inline"><progress max={item.total || 1} value={item.processed} />
          <span>{item.total ? item.processed + '/' + item.total : item.stage}</span></div>}</td>
      <td className="secondary">{dateLabel(item.created_at)}</td>
      <td className="actions">{['failed', 'partial'].includes(item.status)
        ? <button className="button small" onClick={() => retry(item.id)}><RotateCcw size={13} />Retry</button>
        : <button className="icon-button" aria-label={'Open ' + item.name} onClick={() => open(item.id)}><ArrowUpRight size={17}/></button>}</td>
    </tr>)}
  </tbody></table></div>
}

function Overview({ refresh, changed, open, retry, navigate }) {
  const overview = useLoad('/overview', refresh, 2200)
  const docs = useLoad('/documents?limit=5', refresh, 2200)
  const counts = overview.data?.counts || {}
  const stats = [
    ['Total documents', Object.values(counts).reduce((acc, n) => acc + n, 0), 'rose', FileText, 'documents'],
    ['Completed', counts.completed || 0, 'mint', CheckCircle2, 'documents'],
    ['Needs review', (counts.needs_review || 0) + (counts.partial || 0), 'amber', ListChecks, 'review'],
    ['Failed', counts.failed || 0, 'lavender', XCircle, 'processing'],
  ]
  return <>
    <div className="page-heading"><div><h1>Document overview</h1><p>Upload, review, and verify documents in one place.</p></div>
      <button className="button" onClick={() => navigate('search')}><Search size={16} />Search documents</button></div>
    <ErrorText error={overview.error || docs.error} />
    <div className="summary">{stats.map(([label, value, color, Icon, route]) => <button className={'stat ' + color} key={label} onClick={() => navigate(route)}>
      <span className="stat-icon"><Icon size={20} strokeWidth={1.85} /></span><ArrowUpRight className="stat-arrow" size={17} />
      <strong>{overview.data ? value.toLocaleString() : '—'}</strong><span>{label}</span></button>)}</div>
    <div className="overview-grid"><Upload changed={changed} /><ActivityChart data={overview.data?.activity || []} /></div>
    <section className="panel recent"><PanelHeading title="Recent documents" subtitle="Latest files and their current status">
      <button className="button small" onClick={() => navigate('documents')}>View all <ArrowRight size={15} /></button>
    </PanelHeading><DocumentTable items={docs.data?.items || []} open={open} retry={retry} recent loading={docs.loading} /></section>
    {stats[2][1] > 0 && <div className="review-banner"><AlertCircle size={19} /><span><strong>Review needed</strong> {stats[2][1]} document{stats[2][1] === 1 ? '' : 's'} require attention.</span>
      <button className="button primary small" onClick={() => navigate('review')}>Open review queue <ArrowRight size={15} /></button></div>}
  </>
}

function DocumentList({ page, refresh, changed, open, retry }) {
  const [offset, setOffset] = useState(0)
  const [filter, setFilter] = useState('')
  const [query, setQuery] = useState('')
  const [showUpload, setShowUpload] = useState(false)
  const title = { documents: 'Documents', processing: 'Processing', review: 'Review queue' }[page]
  const defaultStatus = page === 'processing' ? 'queued,processing,failed,partial' : page === 'review' ? 'needs_review,partial' : ''
  const docs = useLoad('/documents?' + new URLSearchParams({ status: filter || defaultStatus, q: query, limit: 15, offset }), refresh, 2200)
  return <>
    <div className="page-heading"><div><h1>{title}</h1><p>{{ documents: 'Browse uploaded documents and extracted invoices.', processing: 'Track progress and retry interrupted files.', review: 'Inspect flagged invoices and correct extracted values.' }[page]}</p></div>
      {page === 'documents' && <button className="button primary" onClick={() => setShowUpload(!showUpload)}><Plus size={17} />Upload files</button>}</div>
    {showUpload && <Upload changed={changed} />}
    <section className="panel directory">
      <div className="toolbar">
        <label className="search-input"><Search size={16} /><input aria-label="Filter by filename" placeholder="Filter by filename…" value={query} onChange={(event) => { setQuery(event.target.value); setOffset(0) }} /></label>
        <select aria-label="Filter by status" value={filter} onChange={(event) => { setFilter(event.target.value); setOffset(0) }}>
          <option value="">All statuses</option>{Object.entries(labels).filter(([key]) => ['queued', 'processing', 'completed', 'needs_review', 'partial', 'failed'].includes(key) && (!defaultStatus || defaultStatus.includes(key))).map(([key, value]) => <option value={key} key={key}>{value}</option>)}
        </select>
      </div>
      <ErrorText error={docs.error} />
      <DocumentTable items={docs.data?.items || []} open={open} retry={retry} loading={docs.loading} />
      <Pages offset={offset} total={docs.data?.total || 0} limit={15} setOffset={setOffset} />
    </section>
  </>
}

function SourceView({ document, unit, onUnit }) {
  const [preview, setPreview] = useState(null)
  const [showImage, setShowImage] = useState(false)
  const canRender = document && !['xlsx', 'xls', 'csv'].includes(document.kind)
  const base = unit && document ? '/documents/' + document.id + '/sources/' + unit : null
  const source = useLoad(base)
  useEffect(() => {
    setPreview(null)
    if (!base || !showImage || !canRender) return
    let live = true
    let url
    fetch(apiBase + base + '/preview', { headers: authHeaders() }).then(async (response) => {
      if (!response.ok) throw new Error('Preview unavailable')
      return response.blob()
    }).then((blob) => { if (live) { url = URL.createObjectURL(blob); setPreview(url) } })
      .catch(() => { if (live) setPreview('error') })
    return () => { live = false; if (url) URL.revokeObjectURL(url) }
  }, [base, showImage, canRender])
  return <section className="panel source-panel">
    <PanelHeading title="Source" subtitle={source.data?.label || 'Select a source to inspect'}>
      <div className="source-actions">
        {canRender && <button className="button small" onClick={() => setShowImage(!showImage)}>{showImage ? 'Text' : 'Preview'}</button>}
        <button className="icon-button" aria-label="Previous source" disabled={!unit || unit <= 1} onClick={() => onUnit(unit - 1)}><ChevronLeft size={16}/></button>
        <button className="icon-button" aria-label="Next source" disabled={!unit || !document || unit >= document.total} onClick={() => onUnit(unit + 1)}><ChevronRight size={16}/></button>
      </div>
    </PanelHeading>
    <ErrorText error={source.error || source.data?.error || (preview === 'error' ? 'Source preview is unavailable.' : '')} />
    {showImage && canRender && preview && preview !== 'error' ? <img className="source-image" src={preview} alt={source.data?.label || 'Document source'} />
      : source.data ? <pre>{source.data.content || 'No text on this source.'}</pre>
        : <Empty title={source.loading ? 'Loading source…' : 'No source selected'} icon={ScanText} />}
  </section>
}

function InvoiceEditor({ record, onUnit, saved }) {
  const [edit, setEdit] = useState(false)
  const [values, setValues] = useState({})
  const [reason, setReason] = useState('')
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [history, setHistory] = useState(null)
  const data = record.data
  function begin() {
    setValues({ ...data, line_items: data.line_items.map((item) => ({ ...item })) })
    setReason('')
    setError('')
    setEdit(true)
  }
  async function save(event) {
    event.preventDefault()
    const updates = {}
    for (const [field] of fields) if ((values[field] || null) !== data[field]) updates[field] = values[field] || null
    if (JSON.stringify(values.line_items) !== JSON.stringify(data.line_items)) updates.line_items = values.line_items
    if (!Object.keys(updates).length) { setError('Change a value before saving.'); return }
    setPending(true)
    setError('')
    try {
      await api('/invoices/' + record.id, json('PATCH', { values: updates, reason, version: record.version }))
      setEdit(false)
      setHistory(null)
      saved()
    } catch (error) { setError(error.message) } finally { setPending(false) }
  }
  async function loadHistory() {
    if (history) { setHistory(null); return }
    try { setHistory((await api('/invoices/' + record.id)).history) } catch (error) { setError(error.message) }
  }
  function updateItem(index, key, value) {
    setValues({ ...values, line_items: values.line_items.map((item, idx) => idx === index ? { ...item, [key]: value } : item) })
  }
  return <section className="panel invoice-panel">
    <PanelHeading title="Extracted invoice" subtitle={'Extraction: ' + data.extractor}>
      {!edit && <button className="button small" onClick={begin}>Correct values</button>}
    </PanelHeading>
    <form onSubmit={save}>
      <div className="invoice-fields">{fields.map(([key, label]) => <div key={key} className="invoice-field">
        <label htmlFor={'field-' + key}>{label}</label>
        {edit ? <input id={'field-' + key} value={values[key] ?? ''} onChange={(event) => setValues({ ...values, [key]: event.target.value })} />
          : <strong>{data[key] ?? '—'}</strong>}
        {!edit && data.confidence?.[key] && <span className={'confidence ' + data.confidence[key]} title={confidenceHint[data.confidence[key]]}>{data.confidence[key]} confidence</span>}
        {data.evidence[key]?.unit && <button type="button" className="source-link" onClick={() => onUnit(data.evidence[key].unit)} title={data.evidence[key].quote}>
          <ScanText size={13}/>{data.evidence[key].manual ? 'Original source' : 'Source'}</button>}
      </div>)}</div>
      <div className="line-items">
        <h3>Line items</h3>
        {(edit ? values.line_items : data.line_items).length > 0 ? <div className="table-scroll"><table><thead><tr>
          {itemFields.map((key) => <th key={key}>{fieldLabel(key)}</th>)}{edit && <th>Action</th>}
        </tr></thead><tbody>{(edit ? values.line_items : data.line_items).map((item, index) => <tr key={index}>
          {itemFields.map((key) => <td key={key}>{edit
            ? <input aria-label={'Line ' + (index + 1) + ' ' + fieldLabel(key)} value={item[key] ?? ''} onChange={(event) => updateItem(index, key, event.target.value)} />
            : key === 'description' && item.evidence?.unit
              ? <button type="button" className="source-link" onClick={() => onUnit(item.evidence.unit)}>{item[key] ?? '—'}</button> : item[key] ?? '—'}</td>)}
          {edit && <td><button type="button" className="icon-button" aria-label={'Remove line ' + (index + 1)} onClick={() => setValues({ ...values, line_items: values.line_items.filter((_, i) => i !== index) })}><Trash2 size={15}/></button></td>}
        </tr>)}</tbody></table></div> : <p>No line items were extracted.</p>}
        {edit && <button type="button" className="button small" onClick={() => setValues({ ...values, line_items: [...values.line_items, {}] })}><Plus size={14}/>Add line item</button>}
      </div>
      {edit && <div className="edit-footer"><label>Correction reason<input value={reason} onChange={(event) => setReason(event.target.value)} required maxLength={500} placeholder="Explain what you corrected" /></label>
        <button type="button" className="button" onClick={() => { setEdit(false); setError('') }}>Cancel</button>
        <button className="button primary" disabled={pending} type="submit">{pending ? 'Saving…' : 'Save correction'}</button></div>}
    </form>
    <ErrorText error={error} />
    <div className="validation"><h3>Validation</h3>
      {record.issues.length > 0 ? <ul>{record.issues.map((issue, index) => <li key={index}><AlertCircle size={15}/>{issue.message}</li>)}</ul>
        : <span className="pass"><ShieldCheck size={17}/>All validation checks passed</span>}
      <button className="button small" onClick={loadHistory}><History size={15}/>Correction history</button>
      {history && (history.length ? <ul className="audit">{history.map((entry) => <li key={entry.version}><span>{entry.reason}</span><small>{dateLabel(entry.created_at)}</small></li>)}</ul>
        : <p>No corrections have been recorded.</p>)}
    </div>
  </section>
}

function DocumentDetail({ selection, close, refresh, changed, retry }) {
  const { id, invoiceId, sourceUnit } = selection
  const doc = useLoad('/documents/' + id, refresh, 2100)
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState(invoiceId || '')
  const [unit, setUnit] = useState(sourceUnit || null)
  const [failed, setFailed] = useState(false)
  const records = useLoad('/documents/' + id + '/invoices?limit=15&offset=' + offset, refresh, 2300)
  const direct = useLoad(selected ? '/invoices/' + selected : null, refresh, 2500)
  const failures = useLoad(failed ? '/documents/' + id + '/sources?errors=true&limit=100' : null, refresh)
  const record = selected ? direct.data?.id === selected ? direct.data : null : records.data?.items[0]
  const currentUnit = unit || record?.source_units[0] || (doc.data?.processed ? 1 : null)
  return <>
    <button className="back-button" onClick={close}><ArrowLeft size={17}/>Back to workspace</button>
    <div className="page-heading"><div><h1>{doc.data?.name || 'Document detail'}</h1>
      <p>{doc.data ? <><Badge status={doc.data.status} /> <span className="detail-count">{doc.data.processed.toLocaleString()}{doc.data.total ? ' / ' + doc.data.total.toLocaleString() : ''} source units processed</span></> : 'Loading document…'}</p></div>
      {doc.data && ['failed', 'partial'].includes(doc.data.status) && <button className="button primary" onClick={() => retry(id)}><RotateCcw size={16}/>Retry processing</button>}
      {doc.data && ['completed', 'needs_review'].includes(doc.data.status) && <button className="button" title="Extract again with the current rules and LLM settings. Corrections are kept." onClick={() => retry(id)}><RotateCcw size={16}/>Reprocess</button>}</div>
    <ErrorText error={doc.error || records.error || direct.error || doc.data?.error} />
    {doc.data?.status === 'processing' && <progress className="wide-progress" value={doc.data.processed} max={doc.data.total || 1} />}
    {doc.data?.failed_units > 0 && <div className="panel failure-panel"><button className="button small" onClick={() => setFailed(!failed)}>{failed ? 'Hide' : 'Show'} failed sources ({doc.data.failed_units})</button>
      {failed && failures.data?.items.map((item) => <button key={item.unit} className="source-link" onClick={() => setUnit(item.unit)}>{item.label} · {item.error}</button>)}</div>}
    <div className="detail-grid">
      <div>
        {records.data?.total > 0 && <div className="panel invoice-picker"><label>Invoice <select value={selected || records.data.items[0]?.id || ''} onChange={(event) => { setSelected(event.target.value); setUnit(null) }}>
          {selected && !records.data.items.some((item) => item.id === selected) && <option value={selected}>{record?.data.number || 'Selected invoice'}</option>}
          {records.data.items.map((item) => <option key={item.id} value={item.id}>{item.data.number || 'Invoice ' + item.ordinal}{item.issues.length ? ' · Review' : ''}</option>)}
        </select></label><Pages offset={offset} total={records.data.total} limit={15} setOffset={(value) => { setSelected(''); setUnit(null); setOffset(value) }} /></div>}
        {record ? <InvoiceEditor key={record.id} record={record} onUnit={setUnit} saved={changed} />
          : <section className="panel"><Empty title={records.loading ? 'Loading invoices…' : 'No extracted invoices'} text="Use the source panel to inspect the document." /></section>}
      </div>
      <div><SourceView document={doc.data} unit={currentUnit} onUnit={setUnit} />
        {doc.data?.events.length > 0 && <section className="panel events"><PanelHeading title="Processing history" />
          <ul>{doc.data.events.map((event, index) => <li key={index}><span>{event.detail}</span><small>{dateLabel(event.created_at)}</small></li>)}</ul></section>}</div>
    </div>
  </>
}

function SearchPage({ initial, open }) {
  const [query, setQuery] = useState(initial)
  const [executed, setExecuted] = useState(initial)
  const [mode, setMode] = useState('hybrid')
  const [kind, setKind] = useState('')
  const result = useLoad(executed ? '/search?' + new URLSearchParams({ q: executed, mode, kind }) : null)
  return <>
    <div className="page-heading"><div><h1>Search documents</h1><p>Find invoices and jump to the matching source.</p></div></div>
    <section className="panel search-panel">
      <form className="toolbar" onSubmit={(event) => { event.preventDefault(); setExecuted(query.trim()) }}>
        <label className="search-input grow"><Search size={18}/><input aria-label="Query" maxLength={200} placeholder="Invoice number, supplier, or subject…" value={query} onChange={(event) => setQuery(event.target.value)} /></label>
        <select aria-label="Search mode" value={mode} onChange={(event) => setMode(event.target.value)}><option value="hybrid">Hybrid</option><option value="keyword">Keyword</option><option value="semantic">Semantic</option></select>
        <select aria-label="Search format" value={kind} onChange={(event) => setKind(event.target.value)}><option value="">All formats</option>{['pdf', 'xlsx', 'xls', 'csv', 'jpg', 'png', 'tiff'].map((value) => <option key={value}>{value}</option>)}</select>
        <button className="button primary"><Search size={16}/>Search</button>
      </form>
      <ErrorText error={result.error} />
      {result.data?.degraded && <p className="secondary">Semantic model unavailable. Showing keyword matches.</p>}
      {result.data?.items.length ? <ul className="search-results">{result.data.items.map((item, index) => <li key={index}>
        <FileIcon kind={item.kind}/><div><button className="file-cell" onClick={() => open(item.document_id, item.invoice_id, item.unit)}>{item.name}</button>
          <p>{item.excerpt}</p></div><Badge status={item.status}/></li>)}</ul> : <Empty icon={Search} title={result.loading ? 'Searching…' : executed ? 'No results found' : 'Search your workspace'}
        text={executed ? '' : 'Enter an invoice number, supplier, or phrase.'} />}
    </section>
  </>
}

function ComparePage({ open, refresh }) {
  const documents = useLoad('/documents?status=completed,needs_review,partial&limit=100', refresh, 3500)
  const [left, setLeft] = useState([])
  const [right, setRight] = useState([])
  const [comparison, setComparison] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [offset, setOffset] = useState(0)
  const [revision, setRevision] = useState(0)
  const history = useLoad('/comparisons', revision)
  const result = useLoad(comparison ? '/comparisons/' + comparison + '?limit=12&offset=' + offset : null, refresh)
  async function compare(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      setComparison((await api('/comparisons', json('POST', { left, right }))).id)
      setOffset(0)
      setRevision(revision + 1)
    } catch (error) { setError(error.message) } finally { setBusy(false) }
  }
  const options = (documents.data?.items || []).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)
  function select(event, set) { set(Array.from(event.target.selectedOptions, (option) => option.value)) }
  return <>
    <div className="page-heading"><div><h1>Compare documents</h1><p>Verify invoices across PDFs and spreadsheets.</p></div></div>
    <section className="panel"><PanelHeading title="New comparison" subtitle="Choose documents on each side. Use Ctrl or Command to select more than one." />
      <form className="compare-form" onSubmit={compare}>
        <label>Left documents<select aria-label="Left documents" multiple value={left} onChange={(event) => select(event, setLeft)}>{options}</select></label>
        <label>Right documents<select aria-label="Right documents" multiple value={right} onChange={(event) => select(event, setRight)}>{options}</select></label>
        <button className="button primary" disabled={busy || !left.length || !right.length}><Columns2 size={16}/>{busy ? 'Comparing…' : 'Compare documents'}</button>
      </form><ErrorText error={error || documents.error} /></section>
    {!!history.data?.items.length && <section className="panel comparison-history"><PanelHeading title="Comparison history" />
      <select aria-label="Saved comparisons" value={comparison} onChange={(event) => { setComparison(event.target.value); setOffset(0) }}><option value="">Choose a comparison</option>
        {history.data.items.map((item) => <option key={item.id} value={item.id}>{[...item.left_ids, ...item.right_ids].map((id) => documents.data?.items.find((doc) => doc.id === id)?.name || id.slice(0, 8)).join(' · ')}</option>)}</select></section>}
    {comparison && <section className="panel comparison-results"><PanelHeading title="Verification results" />
      <ErrorText error={result.error} />
      {result.data && <><div className="comparison-summary">{Object.entries(result.data.counts).map(([key, value]) => <div key={key}><Badge status={key} /><strong>{value}</strong></div>)}</div>
        {result.data.items.length ? result.data.items.map((item, index) => <article key={index} className="comparison-item">
          <Badge status={item.status} /><div className="comparison-sides">{[item.left, item.right].map((side, idx) => <div key={idx}>
            {side.length ? side.map((record) => <button className="source-link" key={record.id} onClick={() => open(record.document_id, record.id, record.source_units[0])}>
              {record.data.number || 'Unnumbered invoice'} · {record.name}<ArrowUpRight size={13}/></button>) : <span>—</span>}</div>)}</div>
          {item.differences.length > 0 && <div className="table-scroll"><table><thead><tr><th>Field</th><th>Left</th><th>Right</th></tr></thead>
            <tbody>{item.differences.map((diff) => <tr key={diff.field}><td>{fieldLabel(diff.field)}</td>
              {[diff.left, diff.right].map((value, i) => <td key={i}>{Array.isArray(value) ? value.map((line, j) => <div key={j}>{line.description} · {line.quantity} × {line.unit_price} = {line.amount}</div>) : value}</td>)}
            </tr>)}</tbody></table></div>}
          {item.uncertain.length > 0 && <p className="secondary">Unavailable for comparison: {item.uncertain.map(fieldLabel).join(', ')}</p>}
        </article>) : <Empty title="No invoice records to compare" icon={Columns2}/>}
        <Pages offset={offset} total={result.data.total} limit={12} setOffset={setOffset} /></>}
    </section>}
  </>
}

function SettingsPage({ theme, setTheme }) {
  const result = useLoad('/settings')
  return <><div className="page-heading"><div><h1>Settings</h1><p>Manage appearance and inspect workspace capabilities.</p></div></div>
    <section className="panel settings-panel"><PanelHeading title="Appearance" />
      <div className="settings-row"><div><strong>Dashboard theme</strong><p>Choose a light or dark workspace.</p></div><Theme theme={theme} setTheme={setTheme}/></div>
    </section>
    <section className="panel settings-panel"><PanelHeading title="Processing and access" /><ErrorText error={result.error} />
      {result.data && [['Database', result.data.database], ['OCR engine', result.data.ocr ? 'Tesseract available' : 'Tesseract unavailable'],
        ['Invoice extraction', result.data.ai ? 'Rules + LLM (' + result.data.ai_model + ')' : 'Local rules (no LLM configured)'],
        ['Semantic search', result.data.embeddings.backend + ' · ' + result.data.embeddings.model + (result.data.pending_embeddings ? ' · ' + result.data.pending_embeddings + ' passages indexing' : '')], ['Maximum file size', result.data.max_file_mb + ' MiB'],
        ['PDF page limit', result.data.max_pages.toLocaleString()], ['Workspace access', result.data.auth ? 'Access token required' : 'Local workspace']].map(([label, value]) =>
        <div className="settings-row" key={label}><strong>{label}</strong><span>{value}</span></div>)}
    </section></>
}

function Theme({ theme, setTheme }) {
  return <div className="theme" aria-label="Color theme">
    <button aria-label="Light theme" aria-pressed={theme === 'light'} onClick={() => setTheme('light')}><Sun size={16}/></button>
    <button aria-label="Dark theme" aria-pressed={theme === 'dark'} onClick={() => setTheme('dark')}><Moon size={15}/></button>
  </div>
}

function App() {
  const pageFromHash = () => nav.some(([id]) => '#' + id === location.hash) ? location.hash.slice(1) : 'overview'
  const [page, setPage] = useState(pageFromHash)
  const [theme, setTheme] = useState(() => localStorage.getItem('doculens-theme') === 'dark' ? 'dark' : 'light')
  const [refresh, setRefresh] = useState(0)
  const [document, setDocument] = useState(null)
  const [quick, setQuick] = useState('')
  const [search, setSearch] = useState('')
  const [notice, setNotice] = useState('')
  const [guide, setGuide] = useState(false)
  const [menu, setMenu] = useState(false)
  const [locked, setLocked] = useState(false)
  const [token, setToken] = useState('')
  const [authError, setAuthError] = useState('')
  const changed = () => setRefresh((value) => value + 1)
  function navigate(next) { setDocument(null); setPage(next); setMenu(false); location.hash = next }
  function open(id, invoiceId = null, sourceUnit = null) {
    setDocument({ id, invoiceId, sourceUnit })
    window.scrollTo(0, 0)
  }
  async function retry(id) {
    try { await api('/documents/' + id + '/retry', { method: 'POST' }); setNotice('Processing queued'); changed() }
    catch (error) { setNotice(error.message) }
  }
  useEffect(() => {
    const update = () => { setDocument(null); setPage(pageFromHash()) }
    const lock = () => setLocked(true)
    window.addEventListener('hashchange', update)
    window.addEventListener('workspace-locked', lock)
    return () => { window.removeEventListener('hashchange', update); window.removeEventListener('workspace-locked', lock) }
  }, [])
  useEffect(() => { window.document.documentElement.dataset.theme = theme; localStorage.setItem('doculens-theme', theme) }, [theme])
  useEffect(() => {
    if (!notice) return
    const timer = setTimeout(() => setNotice(''), 4500)
    return () => clearTimeout(timer)
  }, [notice])
  useEffect(() => {
    if (!guide) return
    const close = (event) => { if (event.key === 'Escape') setGuide(false) }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [guide])
  async function unlock(event) {
    event.preventDefault()
    sessionStorage.setItem('doculens-token', token)
    try {
      await api('/settings')
      setLocked(false)
      setToken('')
      setAuthError('')
      changed()
    } catch (error) { sessionStorage.removeItem('doculens-token'); setAuthError(error.message) }
  }
  return <div className="shell">
    {menu && <button className="mobile-scrim" aria-label="Close navigation" onClick={() => setMenu(false)} />}
    <aside className={'sidebar ' + (menu ? 'is-open' : '')}>
      <button className="brand" onClick={() => navigate('overview')} aria-label="DocuLens home"><span><ScanText size={21} strokeWidth={2.1}/></span>DocuLens</button>
      <nav aria-label="Workspace">{nav.map(([id, label, Icon]) => <button key={id} aria-current={id === page ? 'page' : undefined}
        className={id === page ? 'selected' : ''} onClick={() => navigate(id)}><Icon size={19} strokeWidth={1.8}/>{label}</button>)}</nav>
      <div className="sidebar-footer"><div className="guide-icon"><BookOpen size={17}/></div><strong>Quick start</strong>
        <p>Learn how to process and verify your first invoice.</p><button className="button small" onClick={() => setGuide(true)}>View guide <ArrowRight size={14}/></button></div>
    </aside>
    <div className="workspace">
      <header className="topbar"><div className="top-title"><button className="icon-button mobile-toggle" aria-label="Open navigation" onClick={() => setMenu(true)}><Menu size={21}/></button>
        <span>{nav.find(([id]) => id === page)?.[1]}</span></div>
        <div className="top-actions">
          <form className="search-input global-search" onSubmit={(event) => { event.preventDefault(); if (quick.trim()) { setSearch(quick.trim()); navigate('search') } }}>
            <Search size={17}/><input aria-label="Search workspace" placeholder="Search documents or invoices…" value={quick} onChange={(event) => setQuick(event.target.value)} /></form>
          <Theme theme={theme} setTheme={setTheme}/>
          <button className="icon-button help-button" aria-label="Quick start guide" onClick={() => setGuide(true)}><CircleHelp size={20}/></button>
        </div>
      </header>
      <main>
        {document ? <DocumentDetail key={document.id + ':' + document.invoiceId + ':' + document.sourceUnit} selection={document} close={() => setDocument(null)} refresh={refresh} changed={changed} retry={retry} />
          : page === 'overview' ? <Overview refresh={refresh} changed={changed} open={open} retry={retry} navigate={navigate} />
            : ['review', 'processing', 'documents'].includes(page) ? <DocumentList key={page} page={page} refresh={refresh} changed={changed} open={open} retry={retry} />
              : page === 'compare' ? <ComparePage open={open} refresh={refresh} />
                : page === 'search' ? <SearchPage key={search} initial={search} open={open} />
                  : <SettingsPage theme={theme} setTheme={setTheme} />}
      </main>
    </div>
    {notice && <div className="toast" role="status">{notice}<button className="icon-button" aria-label="Dismiss notification" onClick={() => setNotice('')}><X size={16}/></button></div>}
    {guide && <div className="modal-shade" onClick={() => setGuide(false)}><section className="modal panel" role="dialog" aria-modal="true" aria-label="Quick start" onClick={(event) => event.stopPropagation()}>
      <PanelHeading title="Quick start"><button className="icon-button" aria-label="Close guide" onClick={() => setGuide(false)}><X size={18}/></button></PanelHeading>
      <ol><li>Upload PDFs, images, spreadsheets, or CSV files from Overview.</li><li>Watch background processing on the Processing page.</li>
        <li>Open a document from Review Queue, inspect its source, and save any corrections.</li><li>Use Compare to cross-check invoices or Search to find their source.</li></ol>
    </section></div>}
    {locked && <div className="modal-shade"><section className="modal panel" role="dialog" aria-modal="true" aria-label="Unlock workspace">
      <PanelHeading title="Unlock workspace" subtitle="Enter the access token configured for this instance." />
      <form className="unlock" onSubmit={unlock}><label>Access token<input type="password" autoComplete="off" value={token} onChange={(event) => setToken(event.target.value)} required /></label>
        <ErrorText error={authError}/><button className="button primary">Unlock</button></form>
    </section></div>}
  </div>
}

createRoot(document.getElementById('root')).render(<App />)
