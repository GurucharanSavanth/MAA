# USB-Uncensored-LLM for Windows
## https://huggingface.co/Savanthgc/MAA/resolve/main/USB-Uncensored-LLM.zip 
This Windows x64 edition runs a local llama.cpp engine and browser interface. The upstream repository directs ongoing upstream development to [Uncensored-Local-Studio](https://github.com/techjarves/Uncensored-Local-Studio).

## Start

1. Extract the complete project to a writable folder on a local drive or USB SSD. Run `Windows\install.bat` with internet access. Press Enter to install Qwen3.5-2B Analytics (Q8_0). Setup downloads the selected GGUF, Windows engine, Python and UI assets and verifies their SHA-256 digests.
2. Run `Windows\start-fast-chat.bat`. The launcher displays the backend and opens the local address in your browser. It tries an available Intel Vulkan device, then CPU. Use `--backend cpu` or `--backend intel` to test a specific backend. The Intel GPU path requires a compatible driver. An installed alternative can be selected with `--model CATALOG_ID`.
3. Choose **SPSS Statistics** or **Tableau Desktop** under **Answer in**. Enter one column title per line, or attach a data table and select its worksheet. Enter a question such as “Use linear regression to predict Sales from Advertising.” The guide lists menu choices, field assignments and where to find the result. Open your dataset in the named application to follow it.
4. For Excel, select **Chat / Excel**, attach a workbook and ask your question. The model maps the request to worksheet operations. Supported calculations run locally and show the cell ranges, formulas and results.

The browser and inference engine use two local loopback ports assigned at startup. Both must be permitted. Chats and preferences stay in server or tab memory for the session. Press Ctrl+C in the launcher to end the session. Closing the browser alone leaves the server running. The application does not configure Windows, browser or endpoint monitoring policies. Older installations may contain history or logs created by their former versions.

## Inputs and scope

The attachment control accepts up to eight files, 10 MiB per file and 20 MiB combined. Each mapped workbook is limited to 24,000 cells and 256 KiB of mapped JSON. Supported tabular inputs include XLSX, XLSM, XLS, CSV, TSV, SAV, ZSAV and packaged Tableau workbooks with embedded CSV or Excel data. Export Hyper/TDE data to CSV or XLSX first. The default model runs in text mode. PDF text extraction requires a text layer.

Column titles support procedural answers. Numerical findings require observations. Procedures in the software guide are enumerated in `Shared/software_guides.py`. Some guides report an independent worksheet check. Others show how to obtain the result in the desktop application.

## Intel builds and checks

The default install uses pinned x64 llama.cpp release binaries. For a build tailored to the current PC, install Git, CMake and Visual Studio 2022 C++ build tools. Run `Windows\build-native.ps1` in PowerShell. Add `-Vulkan` with the Vulkan SDK installed to compile the GPU variant. Native builds take priority at launch and may require recompilation on another CPU.

Run `Windows\start-fast-chat.bat --check` for an on-device Excel, SPSS and Tableau smoke test with elapsed times. Repeat with `--backend cpu` or `--backend intel` to compare your own hardware.

Run `python check_codebase.py` using a development Python installation to check source syntax and run regression tests. PowerShell and Node enable their respective syntax checks. The browser tests use Playwright and Chromium. The optional live test reads the engine endpoint and model ID from the environment as described in `tests/test_live_model.py`.
