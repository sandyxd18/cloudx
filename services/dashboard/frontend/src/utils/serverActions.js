// The server states in which compute-api accepts each action from the Actions menus. An action not listed here
// (lock, unlock, delete) is offered in any state.
const WHEN = {
  start: ['SHUTOFF', 'ERROR'],
  stop: ['ACTIVE'],
  reboot: ['ACTIVE'],
  pause: ['ACTIVE'],
  resume: ['PAUSED'],
  suspend: ['ACTIVE'],
  unsuspend: ['SUSPENDED'],
  rescue: ['ACTIVE'],
  'trigger-crash-dump': ['ACTIVE', 'PAUSED', 'RESCUE'],
  shelve: ['ACTIVE', 'SHUTOFF'],
  unshelve: ['SHELVED_OFFLOADED'],
  confirmResize: ['VERIFY_RESIZE'],
  revertResize: ['VERIFY_RESIZE'],
  liveMigrate: ['ACTIVE'],
}

export const canRun = (action, status) => (WHEN[action] ? WHEN[action].includes(status) : true)
