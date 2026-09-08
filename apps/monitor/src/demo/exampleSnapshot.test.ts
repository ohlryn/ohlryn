import publishedSnapshot from '../../../../docs/examples/live-observation-v1.json'
import { exampleSnapshot } from './exampleSnapshot'

it('keeps demo mode on the published public v1 fixture', () => {
  expect(exampleSnapshot).toEqual(publishedSnapshot)
})
