import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { useConnectionStore } from '../store/connectionStore'
import { Strategy } from './Strategy'
import { Universe } from './Universe'

afterEach(() => vi.unstubAllGlobals())

const unavailable = {
  availability: 'unavailable',
  reason: 'artifact-not-recorded',
  value: null,
}

beforeEach(() => {
  useConnectionStore.setState({
    connections: [
      {
        id: 'canary',
        name: 'Canary',
        baseUrl: 'http://127.0.0.1:8000',
      },
    ],
    selectedConnectionId: 'canary',
  })
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(unavailable))))
})

it.each([
  ['/strategy/canary', '/strategy/:connectionId', <Strategy />],
  ['/universe/canary', '/universe/:connectionId', <Universe />],
])('renders outer market availability on %s instead of loading forever', async (entry, path, page) => {
  render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path={path} element={page} />
      </Routes>
    </MemoryRouter>,
  )

  expect(await screen.findByText(/artifact-not-recorded/)).toBeInTheDocument()
  expect(screen.queryByText(/Loading/)).not.toBeInTheDocument()
})
