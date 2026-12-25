## Files
- src/slugify.py
- tests/test_slugify.py

## Test Command
```bash
python3 -m unittest tests/test_slugify.py -v
```

## Instructions
Implement `slugify(text: str) -> str` in `src/slugify.py` using only the Python standard library:
- Lowercase the input and normalize Unicode characters to ASCII (`unicodedata.normalize("NFKD", ...)`).
- Replace non-alphanumeric runs with a single hyphen (`-`).
- Strip leading and trailing hyphens.
- Return an empty string when input contains no alphanumeric characters.

Create `tests/test_slugify.py` using `unittest` covering:
- Basic phrases with spaces and mixed case (`"Hello World"` -> `"hello-world"`).
- Punctuation and repeated separators (`"foo -- bar!! baz"` -> `"foo-bar-baz"`).
- Accented characters (`"Café Crème"` -> `"cafe-creme"`).
- Leading/trailing hyphens and empty/punctuation-only input (`"---"` -> `""`).
