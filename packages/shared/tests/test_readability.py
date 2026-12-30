from newsletter_shared.readability import extract_article, extract_for_url


def test_strips_noise_and_link_farms():
    page = (
        "<html><body>"
        "<div class='sidebar-promo'>Subscribe now! Buy our plan!</div>"
        "<div class='cookie-consent'>Accept all cookies</div>"
        "<article>"
        "<p><a href='/1'>Link One</a> <a href='/2'>Link Two</a> <a href='/3'>Link Three</a> "
        "<a href='/4'>Link Four</a> <a href='/5'>Link Five</a></p>"
        "<p>NVIDIA announced its next-generation Blackwell Ultra GPU architecture with improved HBM4 bandwidth for inference workloads across data centers.</p>"
        "<p>The system delivers significantly higher throughput per watt and ships to major cloud providers starting next quarter.</p>"
        "</article>"
        "<div class='related-posts'>You may also like these 10 stories</div>"
        "</body></html>"
    )
    out = extract_article(page)
    assert "Blackwell Ultra" in out and "throughput per watt" in out
    assert "Subscribe now" not in out
    assert "Accept all cookies" not in out
    assert "Link One" not in out
    assert "You may also like" not in out


def test_arxiv_specialized_parser():
    page = (
        "<html><body><nav>arXiv nav</nav>"
        "<h1 class='title'>Title: Sparse Attention at Scale</h1>"
        "<div class='authors'>Authors: Alice Wang, Bob Lin</div>"
        "<blockquote class='abstract'>Abstract: We propose a sparse attention mechanism reducing KV cache by 60%.</blockquote>"
        "<td class='tablecell comments'>Accepted at NeurIPS 2026</td>"
        "</body></html>"
    )
    out = extract_for_url("https://arxiv.org/abs/2601.12345", page)
    assert "Title: Sparse Attention at Scale" in out
    assert "Authors: Alice Wang, Bob Lin" in out
    assert "Abstract: We propose a sparse attention mechanism" in out
    assert "Comments: Accepted at NeurIPS 2026" in out
    assert "arXiv nav" not in out


def test_arxiv_html_is_the_whole_paper():
    page = ("<html><body><article class='ltx_document'><h1 class='ltx_title'>T</h1><div class='ltx_authors'>Alice, MIT</div>"
            "<div class='ltx_abstract'><p>We propose X.</p></div><section><p>Table 2 shows <math>W<annotation>\\LaTeX</annotation></math> +15.5%.</p></section>"
            "<section class='ltx_bibliography'><p>[1] Someone. 2020.</p></section></article></body></html>")
    out = extract_for_url("https://arxiv.org/html/2601.12345", page, paragraphs=False)
    assert "Alice, MIT" in out and "We propose X." in out and "+15.5%" in out
    assert "LaTeX" not in out and "Someone" not in out


def test_github_specialized_parser():
    page = (
        "<html><body><header>Sign in Sign up Pricing</header>"
        "<article class='markdown-body'><h1>v2.0 Release</h1>"
        "<p>Added streaming JSON fast path and native Postgres persistence for production deployments.</p>"
        "</article></body></html>"
    )
    out = extract_for_url("https://github.com/org/repo/releases/tag/v2.0", page)
    assert "v2.0 Release" in out and "Postgres persistence" in out
    assert "Sign in" not in out


def test_hn_specialized_parser():
    page = (
        "<html><body><div class='toptext'>Show HN: Local LLM newsletter pipeline.</div>"
        "<div class='commtext'>Great work on reducing prompt overhead!</div>"
        "</body></html>"
    )
    out = extract_for_url("https://news.ycombinator.com/item?id=12345", page)
    assert "Show HN: Local LLM newsletter pipeline." in out
    assert "[comment] Great work on reducing prompt overhead!" in out
