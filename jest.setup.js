import '@testing-library/jest-dom'
import structuredClonePolyfill from '@ungap/structured-clone'

if (typeof global.structuredClone !== 'function') {
  global.structuredClone = structuredClonePolyfill
}

// jsdom's `window.queueMicrotask` re-reports a thrown error through
// `reportException(window, e, window.location.href)`. Once a test has torn the
// document down, reading `window.location` throws
// `TypeError: Cannot read properties of null (reading '_location')` from inside
// jsdom itself, which escapes as an uncaught exception and kills the whole Jest
// worker — the run dies with no failing test to point at.
//
// @zag-js 1.47.0 (pulled in by @ark-ui/react 5.40.0 / @chakra-ui/react 3.38.0)
// queues its MutationObserver callback errors through `queueMicrotask`, so a
// dialog/checkbox observer firing after unmount takes the worker down.
//
// Only the post-teardown case is contained. jsdom's `close()` does
// `delete this._document`, and the `document` getter reads `_document`, so a
// null `window.document` is the teardown signal. Anything thrown while the
// window is still live is rethrown, so a real async failure in application code
// still fails the test instead of being swallowed.
//
// The contained case is silent on purpose: it fires after the test has
// finished, and logging then is itself a Jest failure ("Cannot log after tests
// are done"). The error is a detached-node lookup in zag's dialog observer, not
// a test result.
const originalQueueMicrotask =
  typeof window !== 'undefined'
    ? window.queueMicrotask?.bind(window)
    : undefined
if (originalQueueMicrotask) {
  window.queueMicrotask = (callback) => {
    originalQueueMicrotask(() => {
      try {
        callback()
      } catch (error) {
        if (window.document == null) return // window torn down; see above
        throw error
      }
    })
  }
}
