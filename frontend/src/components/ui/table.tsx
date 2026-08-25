import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * Dense data table primitives.
 *
 * These tables carry wide code data — file paths, qualified symbol names, SHAs
 * — so `Table` always renders inside its own horizontally scrollable
 * container. Constrain the container instead of the page when a table needs a
 * fixed height:
 *
 * @example
 * <Table containerClassName="max-h-[32rem]">
 *   <TableHeader sticky>
 *     <TableRow>
 *       <TableHead>File</TableHead>
 *       <TableHead className="text-right">Risk</TableHead>
 *     </TableRow>
 *   </TableHeader>
 *   <TableBody>
 *     {rows.length === 0 ? (
 *       <TableEmpty colSpan={2}>No files changed.</TableEmpty>
 *     ) : (
 *       rows.map((row) => <TableRow key={row.id}>…</TableRow>)
 *     )}
 *   </TableBody>
 * </Table>
 */

/** Props for {@link Table}. */
export interface TableProps extends React.HTMLAttributes<HTMLTableElement> {
  /** Classes for the scroll container wrapping the `<table>` element. */
  containerClassName?: string;
}

const Table = React.forwardRef<HTMLTableElement, TableProps>(
  ({ className, containerClassName, ...props }, ref) => (
    <div className={cn("relative w-full overflow-x-auto", containerClassName)}>
      <table
        ref={ref}
        className={cn("w-full caption-bottom border-collapse text-sm", className)}
        {...props}
      />
    </div>
  ),
);
Table.displayName = "Table";

/** Props for {@link TableHeader}. */
export interface TableHeaderProps extends React.HTMLAttributes<HTMLTableSectionElement> {
  /** Pin the header row while the container scrolls vertically. */
  sticky?: boolean;
}

const TableHeader = React.forwardRef<HTMLTableSectionElement, TableHeaderProps>(
  ({ className, sticky = false, ...props }, ref) => (
    <thead
      ref={ref}
      className={cn(
        "[&_tr]:border-b [&_tr]:border-border",
        sticky && "sticky top-0 z-10 bg-card",
        className,
      )}
      {...props}
    />
  ),
);
TableHeader.displayName = "TableHeader";

const TableBody = React.forwardRef<
  HTMLTableSectionElement,
  React.HTMLAttributes<HTMLTableSectionElement>
>(({ className, ...props }, ref) => (
  <tbody ref={ref} className={cn("[&_tr:last-child]:border-0", className)} {...props} />
));
TableBody.displayName = "TableBody";

const TableFooter = React.forwardRef<
  HTMLTableSectionElement,
  React.HTMLAttributes<HTMLTableSectionElement>
>(({ className, ...props }, ref) => (
  <tfoot
    ref={ref}
    className={cn(
      "border-t border-border bg-muted/40 font-medium [&>tr]:last:border-b-0",
      className,
    )}
    {...props}
  />
));
TableFooter.displayName = "TableFooter";

/** Props for {@link TableRow}. */
export interface TableRowProps extends React.HTMLAttributes<HTMLTableRowElement> {
  /** Render the row as clickable: pointer cursor plus a keyboard focus ring. */
  interactive?: boolean;
}

const TableRow = React.forwardRef<HTMLTableRowElement, TableRowProps>(
  ({ className, interactive = false, ...props }, ref) => (
    <tr
      ref={ref}
      className={cn(
        "border-b border-border transition-colors hover:bg-muted/40 data-[state=selected]:bg-accent",
        interactive &&
          "cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
        className,
      )}
      {...props}
    />
  ),
);
TableRow.displayName = "TableRow";

const TableHead = React.forwardRef<
  HTMLTableCellElement,
  React.ThHTMLAttributes<HTMLTableCellElement>
>(({ className, ...props }, ref) => (
  <th
    ref={ref}
    className={cn(
      "h-9 whitespace-nowrap px-3 text-left align-middle text-xs font-medium uppercase tracking-wide",
      "text-muted-foreground [&:has([role=checkbox])]:w-px [&:has([role=checkbox])]:pr-0",
      className,
    )}
    {...props}
  />
));
TableHead.displayName = "TableHead";

const TableCell = React.forwardRef<
  HTMLTableCellElement,
  React.TdHTMLAttributes<HTMLTableCellElement>
>(({ className, ...props }, ref) => (
  <td
    ref={ref}
    className={cn(
      "px-3 py-2 align-middle [&:has([role=checkbox])]:w-px [&:has([role=checkbox])]:pr-0",
      className,
    )}
    {...props}
  />
));
TableCell.displayName = "TableCell";

const TableCaption = React.forwardRef<
  HTMLTableCaptionElement,
  React.HTMLAttributes<HTMLTableCaptionElement>
>(({ className, ...props }, ref) => (
  <caption ref={ref} className={cn("mt-3 text-xs text-muted-foreground", className)} {...props} />
));
TableCaption.displayName = "TableCaption";

/** Props for {@link TableEmpty}. */
export interface TableEmptyProps extends React.TdHTMLAttributes<HTMLTableCellElement> {
  /** Number of columns the placeholder should span. Required. */
  colSpan: number;
  /** Optional glyph rendered above the message. */
  icon?: React.ReactNode;
  /** Optional action, e.g. a "Clear filters" button. */
  action?: React.ReactNode;
  /** The message. Defaults to "No results." */
  children?: React.ReactNode;
}

/**
 * Full-width placeholder row for an empty result set. Renders its own
 * `<tr>` — drop it directly inside `<TableBody>`.
 */
const TableEmpty = React.forwardRef<HTMLTableCellElement, TableEmptyProps>(
  ({ className, colSpan, icon, action, children, ...props }, ref) => (
    <tr className="border-b border-border">
      <td
        ref={ref}
        colSpan={colSpan}
        className={cn("h-28 px-3 py-6 text-center align-middle", className)}
        {...props}
      >
        <div className="flex flex-col items-center justify-center gap-2 text-sm text-muted-foreground">
          {icon === undefined ? null : (
            <span className="text-muted-foreground/70 [&_svg]:h-6 [&_svg]:w-6" aria-hidden="true">
              {icon}
            </span>
          )}
          <span>{children ?? "No results."}</span>
          {action === undefined ? null : <div className="mt-1">{action}</div>}
        </div>
      </td>
    </tr>
  ),
);
TableEmpty.displayName = "TableEmpty";

export {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableEmpty,
  TableFooter,
  TableHead,
  TableHeader,
  TableRow,
};
