from app.spoken import sanitize_spoken


def test_sanitize_spoken_technical_text_for_turbo_tts():
    assert sanitize_spoken("v2.18.0 took 1,980 ms and 450ms, with 73.4% errors.") == (
        "version 2 point 18 point 0 took 1980 milliseconds and 450 milliseconds, "
        "with 73.4 percent errors."
    )
    assert sanitize_spoken("INC-003 is SEV-1. HTTP 503 on auth-gateway and cdn-edge.") == (
        "incident three is severity one. H T T P 503 on auth gateway and C D N edge."
    )
    assert sanitize_spoken("**checkout-api** (`https://example.com`) is rapid; database class.") == (
        "checkout A P I is rapid, database class."
    )

