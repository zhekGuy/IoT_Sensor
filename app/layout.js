
export const metadata = {
  title: "LoRaWAN IoT Dashboard",
  description: "IoT sensor monitoring platform"
};

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
