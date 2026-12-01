(function () {
  var links = document.querySelectorAll("a[href]");
  for (var i = 0; i < links.length; i++) {
    links[i].addEventListener("click", function (ev) {
      var href = this.getAttribute("href") || "";
      if (!href || href.indexOf(":") >= 0 || href.charAt(0) === "#") return;
      try {
        if (parent && parent.showHelp) {
          ev.preventDefault();
          parent.showHelp(href);
        }
      } catch (e) {}
    });
  }
})();
