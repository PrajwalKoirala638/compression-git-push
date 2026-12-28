# 📚 compression-git-push

**Welcome! 👋** This project helps you keep a Git repository full of PDFs smaller and up to date, with very little effort.

Start `upload.py`, drop files into your repository, and it checks them, compresses the PDFs, commits them and pushes them for you. 🚀

Manuals, datasheets, course notes, research papers, scanned archives: if you share PDFs through Git, this is for you. ❤️

---

## ✨ What it does

- 🔍 **Checks every PDF** page by page and logs each page as good or bad
- 🗜️ **Compresses PDFs** by shrinking high-resolution pictures and removing unused data
- ✅ **Verifies the smaller copy:** words, pictures, links, comments, form fields, bookmarks and attachments
- 🛟 **Uses your original** if the check finds something missing or changed
- 📦 **Uploads your other files too**, unless Git ignores them
- 🔐 **Works with SHA-1 and SHA-256** repositories, detected automatically
- 🧠 **Limits memory** for PDF jobs and lists the PDFs that need more
- 📝 **Explains itself** with detailed, readable logs
- 🔁 **Retries** when the network fails

---

## ⚠️ Read this before your first run

This script **changes and deletes files** and **pushes automatically**. Please try it on a copy of your repository first.

- 💾 **Back up your PDFs.** A smaller copy replaces the original file.
- 🗑️ **Damaged PDFs are deleted.** Turn this off with `DELETE_INVALID_PDFS=0`.
- 🙈 **Check your `.gitignore`.** Every file that is not ignored gets uploaded, including passwords, keys and `.env` files. This matters even more for public repositories.
- 🌫️ **Look over important PDFs.** The check does not detect slight blurring, and a picture shared by several pages can be shrunk more than once.
- ✍️ **Digital signatures become invalid** when a signed PDF is compressed.

---

## 🧰 What you need

- 🐧 Linux
- 🐍 Python 3.12 or newer
- 🔑 SSH access to your Git remote, with the server listed in `~/.ssh/known_hosts`
- 🪪 `user.name` and `user.email` set in Git
- 🌿 A branch that already has a commit and an upstream (`git push -u origin main`)

---

## 🚀 Quick start

**1️⃣ Get the project**

```bash
git clone https://github.com/PrajwalKoirala638/compression-git-push.git
```

**2️⃣ Install the packages** (a virtual environment keeps them separate from your system)

```bash
python3 -m venv ~/upload-env
source ~/upload-env/bin/activate
pip install pymupdf psutil paramiko dulwich==1.2.22
```

> 📌 The SHA-256 support was tested with `dulwich` 1.2.22.

**3️⃣ Go to _your_ repository and start the script**

```bash
cd /path/to/your-repo
DELETE_INVALID_PDFS=0 python3 /path/to/compression-git-push/upload.py
```

**4️⃣ Add files and watch the logs** 👀 Press `Ctrl+C` to stop.

> ⏳ **Uploads are not instant.** A push happens at 100 files, about 1 GB, or 12 hours. To push at least every 5 minutes, add `MAX_SECONDS_BETWEEN_PUSHES=300`.

> 🔄 If your remote uses HTTPS, the script **changes it to SSH** and saves that change.

---

## ⚙️ Settings

Set any of these as environment variables. Every setting is printed at startup.

| Setting                      | Default        | What it does                                             |
| ---------------------------- | -------------- | -------------------------------------------------------- |
| `REPOSITORY_DIRECTORY`       | current folder | Repository to watch                                      |
| `PDF_IMAGE_DPI`              | `150`          | Target resolution for color and gray pictures            |
| `PDF_IMAGE_QUALITY`          | `65`           | JPEG quality, 1 to 100                                   |
| `PDF_MEMORY_LIMIT_MB`        | `auto`         | Memory per PDF job (`0` = no limit)                      |
| `DELETE_INVALID_PDFS`        | `1`            | `0` keeps damaged PDFs                                   |
| `MAX_BATCH_SIZE`             | `100`          | Files per push                                           |
| `MAX_SECONDS_BETWEEN_PUSHES` | `43200`        | Longest wait before a push                               |
| `SSH_KEY_PATH`               | `~/.ssh`       | Key file or folder of keys                               |
| `LOG_LEVEL_NUMBER`           | `1`            | `1` everything, `2` normal, `3` warnings, `4` fatal only |

---

## 🤔 Good to know

- 🆕 Only **new or changed** PDFs are compressed. PDFs already committed stay as they are.
- 🕰️ Old versions remain in Git history, so an existing repository does not shrink by itself.
- 📏 Files over 100 MiB are not uploaded.
- 🧩 Git LFS, submodules, Git hooks and commit signing are not supported.
- 🖥️ A very large PDF may need more memory than your computer has. It stays on your disk and is listed at every start.
- 📜 `upload.sh` is an older Bash version that works differently. This guide covers `upload.py`.

---

## 🌍 Help everyone

Smaller files mean faster downloads and less storage for everyone who clones your repository. 🌱 Here is how you can help:

- ⭐ **Star** the project so others can find it
- 📣 **Share** it with people who keep PDFs in Git
- 🐛 **Report bugs** in the Issues tab, with the relevant log lines (remove private names and addresses first)
- 💡 **Suggest ideas**, such as Windows or macOS support
- 🔧 **Send a pull request:** fork the repository, create a branch, test your change on a throwaway repository, then open the request
- 📖 **Improve this guide** so the next person has an easier start

Beginners are welcome. No contribution is too small! 🤗

---

## 📄 License

Released under the [MIT License](LICENSE). You may use, change and share it under its terms.

**Happy uploading!** 🎉
