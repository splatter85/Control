import tkinter as tk
from tkinter import ttk


def submit():
    result.config(
        text=(
            f"Submitted: {name.get()} | {department.get()} | "
            f"{message.get('1.0', 'end-1c')}"
        )
    )


window = tk.Tk()
window.title("Simple Form Test")
window.geometry("420x260")

frame = ttk.Frame(window, padding=16)
frame.pack(fill="both", expand=True)

ttk.Label(frame, text="Name").grid(row=0, column=0, sticky="w", pady=5)
name = ttk.Entry(frame, width=36)
name.grid(row=0, column=1, sticky="ew", pady=5)

ttk.Label(frame, text="Department").grid(row=1, column=0, sticky="w", pady=5)
department = ttk.Entry(frame, width=36)
department.grid(row=1, column=1, sticky="ew", pady=5)

ttk.Label(frame, text="Message").grid(row=2, column=0, sticky="nw", pady=5)
message = tk.Text(frame, width=28, height=5)
message.grid(row=2, column=1, sticky="ew", pady=5)

ttk.Button(frame, text="Submit", command=submit).grid(
    row=3, column=1, sticky="e", pady=10
)

result = ttk.Label(frame, text="Ready")
result.grid(row=4, column=0, columnspan=2, sticky="w", pady=5)

frame.columnconfigure(1, weight=1)
window.mainloop()
