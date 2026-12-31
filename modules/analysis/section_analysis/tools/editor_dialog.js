function confirmEditorAction(message, action) {
  let dialog = document.querySelector('#editorConfirm');
  if (!dialog) {
    document.body.insertAdjacentHTML('beforeend', `
      <dialog id="editorConfirm" aria-labelledby="editorConfirmTitle" aria-describedby="editorConfirmMessage">
        <form method="dialog">
          <h2 id="editorConfirmTitle">确认操作</h2>
          <p id="editorConfirmMessage"></p>
          <div class="dialogActions">
            <button value="cancel" autofocus>取消</button>
            <button value="confirm" class="primary"></button>
          </div>
        </form>
      </dialog>`);
    dialog = document.querySelector('#editorConfirm');
  }
  if (dialog.dataset.pending) return Promise.resolve(false);
  const invoker = document.activeElement;
  dialog.dataset.pending = "true";
  dialog.returnValue = '';
  dialog.querySelector('p').textContent = message;
  dialog.querySelector('[value=confirm]').textContent = action;
  return new Promise(resolve => {
    dialog.addEventListener('close', () => {
      delete dialog.dataset.pending;
      if (invoker?.isConnected) invoker.focus({preventScroll: true});
      resolve(dialog.returnValue === 'confirm');
    }, {once: true});
    dialog.showModal();
  });
}
