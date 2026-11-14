# Changelog

The canonical changelog lives **inside the package**, at
[`src/shashu/CHANGELOG.md`](src/shashu/CHANGELOG.md).

It is there rather than here so that it ships in the wheel and the sdist:
setuptools can only place files that sit inside the package directory into a
built wheel, and `0.10.0`'s migration guidance is the reason that release
exists — someone who `pip install`s it should be able to read it without
coming back to GitHub.

After installing, read it from the installed package:

```python
from importlib.resources import files
print(files("shashu").joinpath("CHANGELOG.md").read_text(encoding="utf-8"))
```

There is one copy, not two. This file is a pointer.
