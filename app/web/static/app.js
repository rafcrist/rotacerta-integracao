// JavaScript mínimo: atualiza partes da página sem perder filtros, rolagem ou foco.
(function () {
  const INTERVALO = 15000;

  function usuarioDigitando() {
    const ativo = document.activeElement;
    return ativo && (ativo.tagName === "INPUT" || ativo.tagName === "SELECT");
  }

  async function trocar(el) {
    if (usuarioDigitando() || document.hidden) return;
    try {
      const resposta = await fetch(el.dataset.atualizar, { headers: { Accept: "text/html" } });
      if (resposta.ok) el.innerHTML = await resposta.text();  // HTML já escapado pelo servidor
    } catch (_) { /* rede local caiu: mantém o que está na tela */ }
  }

  document.querySelectorAll("[data-atualizar]").forEach(function (el) {
    setInterval(function () { trocar(el); }, INTERVALO);
  });

  // Painel de saúde: recarrega a página inteira, preservando a rolagem.
  const painel = document.querySelector("[data-atualizar-pagina]");
  if (painel) {
    const chave = "rolagem:" + location.pathname;
    const salvo = sessionStorage.getItem(chave);
    if (salvo) window.scrollTo(0, parseInt(salvo, 10));
    setInterval(function () {
      if (document.hidden || window.getSelection().toString()) return;
      sessionStorage.setItem(chave, String(window.scrollY));
      location.reload();
    }, parseInt(painel.dataset.atualizarPagina, 10) * 1000);
  }

  // Detalhe: não recarrega sozinho (atrapalharia a leitura); só avisa que há dados novos.
  const detalhe = document.querySelector("[data-versao-url]");
  if (detalhe) {
    let versao = null;
    setInterval(async function () {
      try {
        const r = await fetch(detalhe.dataset.versaoUrl);
        const atual = (await r.json()).versao;
        if (versao === null) versao = atual;
        else if (atual !== versao) document.getElementById("aviso-novo").hidden = false;
      } catch (_) { /* ignora */ }
    }, INTERVALO);
  }

  const erro = document.querySelector("[data-recarregar]");
  if (erro) setTimeout(function () { location.reload(); }, parseInt(erro.dataset.recarregar, 10) * 1000);
})();
