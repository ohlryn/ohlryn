import '@testing-library/jest-dom/vitest'

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      new Response(
        JSON.stringify({
          availability: 'unavailable',
          reason: 'artifact-not-recorded',
          value: null,
        }),
      ),
    ),
  )
})

afterEach(() => vi.unstubAllGlobals())
